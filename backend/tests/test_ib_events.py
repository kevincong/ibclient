"""The backend's IB connection history (app/core/conn_events.py) and its outage report (backtest/ib_events.py)."""

import json
from datetime import datetime

from backtest import ib_events

from app.core import conn_events
from app.core.ib_connection import ERR_SERVER_LOST, ERR_SERVER_RESTORED, IBConnection
from app.core.market_calendar import NY


def _events(tmp_path):
    rows = []
    for f in sorted((tmp_path / "ib_events").glob("*.jsonl")):
        rows += [json.loads(line) for line in f.read_text().splitlines()]
    return rows


def test_nothing_is_written_unless_the_backend_enabled_it(tmp_path):
    conn_events.record("lost")
    assert _events(tmp_path) == []


def test_connection_changes_are_recorded_once_per_new_error(tmp_path, monkeypatch):
    conn_events.enable()
    conn = IBConnection()
    monkeypatch.setattr(conn, "_schedule_reconnect", lambda: None)
    conn._on_disconnected()
    # an outage's retry loop: the same error again and again, then a new one
    for _ in range(3):
        conn._record_connect_error([(None, "TimeoutError")])
    conn._record_connect_error(
        [(None, "ConnectionResetError: [Errno 54] Connection reset by peer")]
    )
    conn._record_connect_error(
        [(None, "ConnectionResetError: [Errno 54] Connection reset by peer")]
    )
    conn._on_error(-1, ERR_SERVER_LOST, "Connectivity between IB and TWS has been lost.", None)
    conn._on_error(-1, ERR_SERVER_RESTORED, "Connectivity restored", None)
    conn._lose_data("SPY quote is delayed", "quotes")
    conn._lose_data("SPY quote is delayed", "quotes")  # same outage: not a new event
    conn.note_live_data()
    assert [r["event"] for r in _events(tmp_path)] == [
        "lost",
        "connect_failed",
        "connect_failed",
        "server_lost",
        "server_restored",
        "data_lost",
        "data_restored",
    ]


def test_a_clean_shutdown_is_recorded(tmp_path):
    import asyncio

    conn_events.enable()
    conn = IBConnection()
    asyncio.run(conn.disconnect())
    conn._on_disconnected()  # ib_async's event during our own disconnect: not an outage
    assert [r["event"] for r in _events(tmp_path)] == ["stop"]


def _write(root, day, rows):
    root.mkdir(parents=True, exist_ok=True)
    with open(root / f"{day}.jsonl", "a") as f:
        for hm, event, extra in rows:
            ts = datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=NY).timestamp()
            f.write(json.dumps({"ts": ts, "event": event, **extra}) + "\n")


def _at(day, hm):
    return datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=NY).timestamp()


def test_outage_minutes_carry_over_from_the_previous_day(tmp_path):
    root = tmp_path / "ev"
    _write(
        root,
        "2026-12-01",
        [
            ("08:00:00", "start", {}),
            ("08:00:01", "connected", {"client_id": 1}),
            ("23:00:00", "lost", {}),
        ],
    )
    _write(
        root,
        "2026-12-02",
        [
            ("01:35:00", "connect_failed", {"message": "TimeoutError"}),
            ("09:45:00", "connected", {"client_id": 1}),
            ("10:00:00", "data_lost", {"kind": "quotes"}),
            ("10:10:00", "data_restored", {}),
            ("12:00:00", "stop", {}),
            ("12:01:00", "start", {}),
            ("12:01:30", "connected", {"client_id": 1}),
            ("14:00:00", "server_lost", {"code": 1100}),
            ("14:02:00", "server_restored", {"code": 1102}),
        ],
    )
    ss = ib_events.spans("2026-12-02", root)
    a, b = ib_events.rth_window("2026-12-02")
    assert ib_events.overlap_minutes(ss, a, b, ("down",)) == 15 + 2
    assert ib_events.overlap_minutes(ss, a, b, ("off",)) == 1
    assert ib_events.overlap_minutes(ss, a, b, ("unknown",)) == 0.5
    assert ib_events.overlap_minutes(ss, a, b, ("data lost",)) == 10
    # the day starts down (lost at 23:00 the day before), the cause follows the newest error
    assert ss[0].state == "down" and ss[0].start == _at("2026-12-02", "00:00:00")
    assert ss[1].detail == "TimeoutError" and ss[1].end == _at("2026-12-02", "09:45:00")
    text = ib_events.report(["2026-12-02"], root)
    assert "regular session 18 min not ready" in text
    assert "data lost 10 min" in text


def test_a_day_without_any_record_is_unknown_not_connected(tmp_path):
    ss = ib_events.spans("2026-12-02", tmp_path / "none")
    a, b = ib_events.rth_window("2026-12-02")
    assert ib_events.overlap_minutes(ss, a, b, ("unknown",)) == (b - a) / 60


def test_today_ends_at_now(tmp_path):
    root = tmp_path / "ev"
    _write(
        root,
        "2026-12-02",
        [("09:00:00", "start", {}), ("09:00:01", "connected", {}), ("10:00:00", "lost", {})],
    )
    ss = ib_events.spans("2026-12-02", root, now=_at("2026-12-02", "10:30:00"))
    assert ss[-1].state == "down" and ss[-1].end == _at("2026-12-02", "10:30:00")
