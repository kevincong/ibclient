"""Recorder health on /algos/: when each recorder last wrote, and whether it
has gone quiet in a session it should be recording (data that can't be
backfilled)."""

import os
from datetime import datetime

from app.core.market_calendar import NY
from app.services import algo_service as svc

SCANS = {"dir": "scans", "sessions": ["RTH"], "stale_seconds": 600}


def at(day: str, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    y, mo, d = map(int, day.split("-"))
    return datetime(y, mo, d, h, m, tzinfo=NY)


def write(root, day: str, name: str, when: datetime) -> None:
    folder = root / "scans" / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("x")
    os.utime(path, (when.timestamp(), when.timestamp()))


def test_fresh_writes_in_session_are_healthy(tmp_path):
    write(tmp_path, "2026-11-24", "HALTED.csv", at("2026-11-24", "10:00"))
    write(tmp_path, "2026-11-24", "HOT_BY_VOLUME.csv", at("2026-11-24", "10:05"))
    status = svc.recording_status(SCANS, at("2026-11-24", "10:08"), str(tmp_path))
    assert status["expected"] and not status["stale"]
    assert status["age_s"] == 180  # the newest file counts
    assert status["last_write"].startswith("2026-11-24T10:05")


def test_quiet_too_long_in_session_is_stale(tmp_path):
    write(tmp_path, "2026-11-24", "HALTED.csv", at("2026-11-24", "10:00"))
    status = svc.recording_status(SCANS, at("2026-11-24", "10:11"), str(tmp_path))
    assert status["stale"]


def test_grace_after_the_open_then_yesterday_is_not_today(tmp_path):
    write(tmp_path, "2026-11-23", "HALTED.csv", at("2026-11-23", "15:55"))
    early = svc.recording_status(SCANS, at("2026-11-24", "09:35"), str(tmp_path))
    assert not early["expected"] and not early["stale"]  # first scans land ~09:30
    late = svc.recording_status(SCANS, at("2026-11-24", "09:45"), str(tmp_path))
    assert late["expected"] and late["stale"]  # only yesterday's files


def test_outside_its_sessions_nothing_is_stale(tmp_path):
    write(tmp_path, "2026-11-24", "HALTED.csv", at("2026-11-24", "15:55"))
    for now in (at("2026-11-24", "18:00"), at("2026-11-28", "11:00")):  # evening; Saturday
        assert not svc.recording_status(SCANS, now, str(tmp_path))["stale"]


def test_never_written(tmp_path):
    status = svc.recording_status(SCANS, at("2026-11-24", "11:00"), str(tmp_path))
    assert status["last_write"] is None and status["stale"]


def test_only_recorders_report_recording(monkeypatch, tmp_path):
    monkeypatch.setattr(svc, "DATA_DIR", str(tmp_path))
    rows = {a["key"]: a for a in svc.AlgoService().list_algos()}
    recorders = {k for k, a in rows.items() if "recording" in a}
    assert recorders == {"book_recorder", "quote_recorder", "scan_recorder"}
    assert all(a["trades"] is False for k, a in rows.items() if k in recorders)


def test_market_data_down_is_stale_even_while_rows_are_written(tmp_path):
    """The quote recorder writes a row per poll whatever it gets: through a five
    hour outage its file was never more than 5 s old."""
    write(tmp_path, "2026-11-24", "HALTED.csv", at("2026-11-24", "14:00"))
    now = at("2026-11-24", "14:01")
    assert not svc.recording_status(SCANS, now, str(tmp_path))["stale"]
    down = svc.recording_status(SCANS, now, str(tmp_path), data_live=False)
    assert down["stale"] and down["data_down"]
    night = svc.recording_status(SCANS, at("2026-11-24", "20:30"), str(tmp_path), data_live=False)
    assert not night["stale"]  # not a session it records
