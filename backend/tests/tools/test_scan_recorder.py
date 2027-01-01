"""The scan recorder's schedule, files and restart behaviour (no IB)."""

import asyncio
from datetime import date, datetime

import pytest
from backtest.recordings import scans

from app.core.market_calendar import NY
from tools import scan_recorder as sr

DAY = date(2026, 11, 24)  # a Tuesday


def at(hhmm: str, day: date = DAY) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m, 20, tzinfo=NY)


def job(code: str) -> scans.Job:
    return next(j for j in scans.JOBS if j.name == code)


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


def test_opening_imbalances_have_their_own_files(tmp_path, monkeypatch):
    """The same two scan codes run before the open and before the close: a morning list in the
    closing file would be read as a closing one (``read``, the simulator, by code)."""
    names = [j.name for j in scans.JOBS]
    assert len(names) == len(set(names))
    folder, buy, sell = (
        str(tmp_path),
        "TOP_STOCK_BUY_IMBALANCE_ADV_RATIO",
        "TOP_STOCK_SELL_IMBALANCE_ADV_RATIO",
    )
    labels = [s.strftime("%H:%M") for s in job(f"{buy}_OPEN").slots(DAY)]
    assert (labels[0], labels[-1], len(labels)) == ("09:00", "09:29", 30)
    assert job(f"{buy}_OPEN").slots(date(2026, 11, 27))[0].hour == 9  # an early close moves nothing

    morning = _recorder(tmp_path, monkeypatch, at("09:29"))
    asyncio.run(morning.check())
    auction = [(p, q) for p, q in morning.backend.calls if p.endswith("_RATIO")]
    assert [p for p, _ in auction] == [f"/watchlist/scan/{buy}", f"/watchlist/scan/{sell}"]
    assert all(q["filter"] == "stkTypes=inc:CORP" for _, q in auction)
    assert scans.read(folder, DAY, f"{buy}_OPEN") == {"09:29": ["DELL", "SNDK"]}
    assert scans.read(folder, DAY, buy) == {}
    with pytest.raises(scans.ScanNotRecorded):  # at noon: no closing list yet, never the morning's
        scans.SimScans(folder).scan(buy, at("12:00").timestamp())

    evening = _recorder(tmp_path, monkeypatch, at("15:45"))
    asyncio.run(evening.check())
    assert list(scans.read(folder, DAY, buy)) == ["15:45"]
    assert list(scans.read(folder, DAY, f"{buy}_OPEN")) == ["09:29"]
    again = _recorder(tmp_path, monkeypatch, at("09:29"))  # a restart repeats no slot
    asyncio.run(again.check())
    assert again.backend.calls == []


def test_pre_market_lists_have_their_own_files_and_stay_out_of_the_nightly_load(
    tmp_path, monkeypatch
):
    """07:00-09:29 into ``<CODE>_PRE``: the simulator, which asks by code, finds nothing under the
    plain names, and the nightly bars (``symbols_on`` without codes) skip these names."""
    folder, lists = str(tmp_path), ("TOP_TRADE_RATE", "HOT_BY_VOLUME", "TOP_PERC_GAIN")
    for code, every in zip(lists, (1, 1, 5), strict=True):
        labels = [s.strftime("%H:%M") for s in job(f"{code}_PRE").slots(DAY)]
        assert labels[0] == "07:00" and labels[-1] == f"09:{30 - every:02d}"
        assert len(labels) == 150 // every
    early = _recorder(tmp_path, monkeypatch, at("07:00"))
    asyncio.run(early.check())
    assert [p.split("/")[-1] for p, _ in early.backend.calls] == list(lists)
    for code in lists:
        assert scans.read(folder, DAY, f"{code}_PRE") == {"07:00": ["DELL", "SNDK"]}
        assert scans.read(folder, DAY, code) == {}
    assert scans.SimScans(folder).recent("TOP_TRADE_RATE", at("09:31").timestamp(), 1e6) is None
    assert scans.symbols_on(folder, DAY) == []
    assert scans.symbols_on(folder, DAY, ["HOT_BY_VOLUME_PRE"]) == ["DELL", "SNDK"]


def test_movers_into_the_close_and_the_once_a_day_option_scans():
    friday = date(2026, 11, 27)  # 13:00 close
    for code in ("TOP_PERC_LOSE", "TOP_PERC_GAIN"):
        movers = job(code)
        assert [s.strftime("%H:%M") for s in movers.slots(DAY)] == ["15:45", "15:50", "15:55"]
        assert [s.strftime("%H:%M") for s in movers.slots(friday)] == ["12:45", "12:50", "12:55"]
        assert movers.params == scans.CORE
    for code in ("HIGH_OPT_IMP_VOLAT_OVER_HIST", "HOT_BY_OPT_VOLUME"):
        once = job(code)
        assert [s.strftime("%H:%M") for s in once.slots(DAY)] == ["15:30"]
        assert [s.strftime("%H:%M") for s in once.slots(friday)] == ["12:30"]
        assert scans.due(once, at("15:30"), set()) == "15:30"
        assert scans.due(once, at("15:31"), set()) is None  # one slot a day, never backfilled


def test_the_busiest_minute_runs_six_scans():
    """The recorder runs its due scans one after another (about 0.3 s each)."""

    def n_due(t):
        return sum(scans.due(j, at(t), set()) is not None for j in scans.JOBS)

    assert max(n_due(f"{h:02d}:{m:02d}") for h in range(9, 16) for m in range(60)) == 6
    assert n_due("15:45") == 6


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
    from app.services.algos.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "scan_recorder")
    assert entry["script"] == "tools/scan_recorder.py"
    assert entry["trades"] is False and entry["stage"] == "tool"


def test_status_line_is_an_error_on_the_card_only_when_scans_failed():
    from app.services.algos.algo_service import classify

    assert classify(sr.status_line(12, 0)) == "info"
    assert classify(sr.status_line(12, 2)) == "error"


def _clocked(tmp_path, monkeypatch, start: str):
    """A recorder whose clock is ``t[0]`` (New York) and whose log is ``lines``."""
    t = [at(start)]
    lines: list[str] = []
    monkeypatch.setattr(sr, "now_ny", lambda: t[0])
    monkeypatch.setattr(sr, "log", lines.append)
    monkeypatch.setattr(sr.scans, "JOBS", [job("TOP_TRADE_RATE")])  # every minute, 09:30-16:00
    rec = sr.ScanRecorder()
    rec.dir = str(tmp_path)
    rec.backend = FakeBackend()
    rec.backend.answer = {"success": True, "data": {"symbols": ["MU"]}}
    return rec, t, lines


def test_a_failed_request_retried_within_its_slot_is_no_error(tmp_path, monkeypatch):
    """12-02 15:26: one request failed during a backend restart and the slot was recorded
    15 s later. Nothing was lost, so no summary may call it an error."""
    rec, t, _ = _clocked(tmp_path, monkeypatch, "15:25")
    asyncio.run(rec.check())
    t[0] = at("15:26")
    rec.backend.answer = None  # the backend restarting
    asyncio.run(rec.check())
    rec.backend.answer = {"success": True, "data": {"symbols": ["MU"]}}
    t[0] = at("15:26").replace(second=17)
    asyncio.run(rec.check())
    for hhmm in ("15:27", "15:28"):
        t[0] = at(hhmm)
        asyncio.run(rec.check())
    assert rec.failed == 1 and rec.missed == 0
    assert "failed" not in sr.status_line(rec.snapshots, rec.missed)


def test_a_slot_that_ends_unrecorded_is_reported_once(tmp_path, monkeypatch):
    from app.services.algos.algo_service import classify

    rec, t, lines = _clocked(tmp_path, monkeypatch, "15:25")
    asyncio.run(rec.check())  # 15:25 recorded
    rec.backend.answer = None
    for hhmm in ("15:26", "15:27"):  # the 15:26 slot fails throughout
        t[0] = at(hhmm)
        asyncio.run(rec.check())
    rec.backend.answer = {"success": True, "data": {"symbols": ["MU"]}}
    for hhmm in ("15:27", "15:28", "15:29"):
        t[0] = at(hhmm)
        asyncio.run(rec.check())
    assert rec.missed == 1  # 15:26 only, counted once, though checked again after
    assert [x for x in lines if "not recorded" in x] == [
        "TOP_TRADE_RATE 15:26 not recorded within its slot"
    ]
    assert classify(lines[-1]) == "info"  # the slot line itself doesn't alert; the summary does

    summaries = []
    monkeypatch.setattr(sr, "log", summaries.append)
    mono = [0.0]
    monkeypatch.setattr(sr.clock, "monotonic", lambda: mono[0])

    async def check():
        pass

    async def tick(_):
        mono[0] += sr.STATUS_SECONDS
        if len(summaries) >= 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(rec, "check", check)
    monkeypatch.setattr(sr.asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rec.run())
    status = summaries[1:]  # after the start banner
    assert classify(status[0]) == "error" and "1 slots failed to record" in status[0]
    assert all(classify(x) == "info" for x in status[1:]), status


def test_slots_before_the_recorder_started_are_not_counted(tmp_path, monkeypatch):
    """Started mid-day: the morning it wasn't running for isn't reported as missed."""
    rec, t, _ = _clocked(tmp_path, monkeypatch, "12:00")
    asyncio.run(rec.check())
    t[0] = at("12:03")
    asyncio.run(rec.check())
    assert rec.missed == 2  # 12:01 and 12:02 ran while it did and weren't recorded (12:00 was)
    assert scans.read(str(tmp_path), DAY, "TOP_TRADE_RATE").keys() == {"12:00", "12:03"}
