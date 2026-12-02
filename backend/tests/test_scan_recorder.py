"""The scan recorder's schedule, files and restart behaviour (no IB)."""

import asyncio
from datetime import date, datetime

import pytest
from backtest import scans

from app.core.market_calendar import NY
from utils import scan_recorder as sr

DAY = date(2026, 11, 24)  # a Tuesday


def at(hhmm: str, day: date = DAY) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m, 20, tzinfo=NY)


def job(code: str) -> scans.Job:
    return next(j for j in scans.JOBS if j.code == code)


def test_slots_and_what_is_due():
    gap = job("HIGH_OPEN_GAP")
    assert [s.strftime("%H:%M") for s in gap.slots(DAY)] == ["09:31", "09:46", "10:01", "10:16"]
    assert scans.due(gap, at("09:30"), set()) is None  # before the first slot
    assert scans.due(gap, at("09:47"), set()) == "09:46"
    assert scans.due(gap, at("09:47"), {"09:46"}) is None  # already recorded
    assert scans.due(gap, at("10:40"), set()) is None  # never backfills a missed slot
    in_play = job("SCAN_stVolumeVsAvg5min_DESC")
    assert scans.due(in_play, at("11:29"), set()) == "11:25"
    assert scans.due(in_play, at("11:31"), set()) is None
    assert scans.due(gap, at("09:47", date(2026, 11, 28)), set()) is None  # Saturday
    assert scans.due(gap, at("09:47", date(2026, 11, 26)), set()) is None  # Thanksgiving


def test_closing_imbalance_window_follows_an_early_close():
    imb = job("TOP_STOCK_BUY_IMBALANCE_ADV_RATIO")
    assert imb.slots(DAY)[0].strftime("%H:%M") == "15:45" and len(imb.slots(DAY)) == 15
    friday = date(2026, 11, 27)  # 13:00 close
    assert [s.strftime("%H:%M") for s in imb.slots(friday)][:2] == ["12:45", "12:46"]
    assert scans.due(imb, at("15:50", friday), set()) is None


class FakeBackend:
    def __init__(self):
        self.calls, self.answer = [], {"success": True, "data": {"symbols": ["DELL", "SNDK"]}}

    async def get(self, path, params=None):
        self.calls.append((path, params))
        return self.answer

    async def aclose(self):
        pass


def _recorder(tmp_path, monkeypatch, now):
    monkeypatch.setattr(sr, "now_ny", lambda: now)
    rec = sr.ScanRecorder()
    rec.dir = str(tmp_path)
    rec.backend = FakeBackend()
    return rec


def test_records_each_slot_once_and_survives_a_restart(tmp_path, monkeypatch):
    now = at("09:47")
    rec = _recorder(tmp_path, monkeypatch, now)
    asyncio.run(rec.check())
    codes = sorted(p.split("/")[-1] for p, _ in rec.backend.calls)
    assert "HIGH_OPEN_GAP" in codes and "HOT_BY_VOLUME" in codes and "HALTED" in codes
    assert "TOP_STOCK_BUY_IMBALANCE_ADV_RATIO" not in codes  # 15:45-16:00 only
    in_play = dict((p.split("/")[-1], q) for p, q in rec.backend.calls)[
        "SCAN_stVolumeVsAvg5min_DESC"
    ]
    assert in_play == {
        "price_above": "5",
        "avg_volume_above": "1000000",
        "market_cap_above_m": "1000",
        "limit": 50,
        "filter": "stkTypes=inc:CORP",
    }
    assert scans.read(str(tmp_path), DAY, "HIGH_OPEN_GAP") == {"09:46": ["DELL", "SNDK"]}
    calls = len(rec.backend.calls)
    asyncio.run(rec.check())
    assert len(rec.backend.calls) == calls  # same slots: nothing asked again

    again = _recorder(tmp_path, monkeypatch, now)  # a restart reads the files
    asyncio.run(again.check())
    assert again.backend.calls == []
    assert scans.symbols_on(str(tmp_path), DAY) == ["DELL", "SNDK"]


def test_empty_and_failed_scans(tmp_path, monkeypatch):
    rec = _recorder(tmp_path, monkeypatch, at("09:47"))
    rec.backend.answer = {"success": True, "data": {"symbols": []}}
    asyncio.run(rec.record(job("HALTED"), "09:45"))
    assert scans.read(str(tmp_path), DAY, "HALTED") == {"09:45": []}  # scanned, nothing matched
    rec.backend.answer = None  # backend down
    assert asyncio.run(rec.record(job("HOT_BY_VOLUME"), "09:45")) is False
    assert rec.failed == 1 and scans.read(str(tmp_path), DAY, "HOT_BY_VOLUME") == {}
    rec.backend.answer = {"success": True, "data": {"symbols": ["MU"]}}
    asyncio.run(rec.check())  # retried while the slot is open
    assert scans.read(str(tmp_path), DAY, "HOT_BY_VOLUME") == {"09:45": ["MU"]}


def test_scan_recorder_is_registered_as_a_non_trading_tool():
    from app.services.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "scan_recorder")
    assert entry["script"] == "utils/scan_recorder.py"
    assert entry["trades"] is False and entry["stage"] == "tool"


def test_status_line_is_an_error_on_the_card_only_when_scans_failed():
    from app.services.algo_service import classify

    assert classify(sr.status_line(12, 0)) == "info"
    assert classify(sr.status_line(12, 2)) == "error"


def test_a_failure_is_reported_in_one_summary_only(monkeypatch):
    """The summary counts failures since the previous one: an old failure must not turn
    every later summary into a new error line (one Discord alert each)."""
    lines: list[str] = []
    monkeypatch.setattr(sr, "log", lines.append)
    rec = sr.ScanRecorder()
    t = [0.0]
    monkeypatch.setattr(sr.clock, "monotonic", lambda: t[0])

    async def check():
        pass

    async def stop(_):
        t[0] += sr.STATUS_SECONDS
        if len(lines) >= 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(rec, "check", check)
    monkeypatch.setattr(sr.asyncio, "sleep", stop)
    rec.failed = 1  # a scan failed before the first summary
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rec.run())
    summaries = lines[1:]
    assert "1 scans failed" in summaries[0]
    assert all("failed" not in s for s in summaries[1:]), summaries
