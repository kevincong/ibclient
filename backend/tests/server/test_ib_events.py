"""The backend's IB connection history (app/core/ib/conn_events.py) and its outage report (backtest/recordings/ib_events.py)."""

import json
from datetime import datetime

from backtest.recordings import ib_events

from app.core.ib import conn_events
from app.core.ib.ib_connection import ERR_SERVER_LOST, ERR_SERVER_RESTORED, IBConnection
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


def test_a_hung_tws_is_recorded_from_its_first_unanswered_heartbeat(tmp_path, monkeypatch):
    """2026-12-01 23:29: TWS froze with its socket open, so nothing said "lost" and the
    outage report would have read the night as connected."""
    from app.core.ib import ib_connection as ib_mod

    now = [100.0]
    monkeypatch.setattr(ib_mod.time, "time", lambda: now[0])  # conn_events reads it too
    conn_events.enable()
    conn = IBConnection()
    for t, answered in ((100.0, False), (160.0, False), (220.0, True)):
        now[0] = t
        conn.note_heartbeat(answered)  # 100 first miss, 160 second -> unresponsive, 220 answers
    rows = _events(tmp_path)
    assert [r["event"] for r in rows] == ["unresponsive", "responsive"]
    assert rows[0]["since"] == 100.0 and rows[0]["misses"] == 2


def test_a_hang_counts_as_down_until_tws_answers_or_the_session_is_replaced(tmp_path):
    root = tmp_path / "ev"
    day = "2026-12-02"
    _write(
        root,
        day,
        [
            ("09:00:00", "start", {}),
            ("09:00:01", "connected", {"client_id": 1}),
            ("10:02:00", "unresponsive", {"since": _at(day, "10:00:00"), "misses": 2}),
            ("10:20:00", "responsive", {}),
            ("11:02:00", "unresponsive", {"since": _at(day, "11:00:00"), "misses": 2}),
            ("11:30:00", "lost", {}),
            ("11:31:00", "connected", {"client_id": 1}),
        ],
    )
    ss = ib_events.spans(day, root)
    a, b = ib_events.rth_window(day)
    assert ib_events.overlap_minutes(ss, a, b, ("down",)) == 20 + 31
    hung = [s for s in ss if s.detail == "TWS connected but not answering"]
    assert hung[0].start == _at(day, "10:00:00") and hung[0].end == _at(day, "10:20:00")


def _runtime(opened, timed_out=0, errors=None):
    return {
        "since": "2026-12-02T09:00:00-05:00",
        "requests": {"opened": opened, "answered": opened - timed_out, "refused": 0,
                     "failed": 0, "timed_out": timed_out, "abandoned": 0,
                     "disconnected": 0, "waiting": 0},
        "throttling": False, "throttle_starts": 2, "queued_most": 3, "streams": {},
        "streams_refused": 0, "errors": errors or {}, "warnings": {},
    }  # fmt: skip


def test_a_lost_session_saves_its_counts_before_the_lost_event(tmp_path, monkeypatch):
    """ib_async's counts die with the IB session: a lost connection writes them first."""
    conn_events.enable()
    conn = IBConnection()
    monkeypatch.setattr(conn, "_schedule_reconnect", lambda: None)
    monkeypatch.setattr(conn, "runtime_status", lambda: _runtime(40, 3, {"162": 2}))
    conn._on_disconnected()
    rows = _events(tmp_path)
    assert [r["event"] for r in rows] == ["runtime", "lost"]
    assert rows[0]["reason"] == "lost" and rows[0]["requests"]["timed_out"] == 3


def test_a_clean_stop_saves_the_connected_session_counts(tmp_path, monkeypatch):
    import asyncio

    conn_events.enable()
    conn = IBConnection()
    monkeypatch.setattr(IBConnection, "connected", property(lambda self: True))
    monkeypatch.setattr(conn, "runtime_status", lambda: _runtime(10))
    conn.ib = type("FakeIB", (), {"disconnect": lambda self: None})()
    asyncio.run(conn.disconnect())
    assert [(r["event"], r.get("reason")) for r in _events(tmp_path)] == [
        ("runtime", "stop"),
        ("stop", None),
    ]


def test_the_session_counts_are_saved_hourly_while_connected(tmp_path, monkeypatch):
    import asyncio

    from app.core.ib import ib_connection as ib_mod

    conn_events.enable()
    conn = IBConnection()
    monkeypatch.setattr(ib_mod, "RUNTIME_SNAPSHOT_SECONDS", 0.01)
    monkeypatch.setattr(IBConnection, "connected", property(lambda self: True))
    monkeypatch.setattr(conn, "runtime_status", lambda: _runtime(5))

    async def run():
        task = asyncio.create_task(conn._runtime_snapshots())
        await asyncio.sleep(0.05)
        conn._closing = True
        await asyncio.wait_for(task, 1)

    asyncio.run(run())
    rows = _events(tmp_path)
    assert rows and {(r["event"], r["reason"]) for r in rows} == {("runtime", "hourly")}


def test_the_outage_report_shows_each_sessions_last_counts_and_ignores_them_for_spans(tmp_path):
    root = tmp_path / "ev"
    day = "2026-12-02"
    early = {**_runtime(100), "ny": f"{day} 10:00:00", "pid": 1, "reason": "hourly"}
    total = {**_runtime(250, 4, {"162": 3, "322": 1}), "ny": f"{day} 11:00:00", "pid": 1,
             "reason": "lost"}  # fmt: skip
    _write(root, "2026-12-01", [("23:00:00", "start", {}), ("23:00:01", "connected", {})])
    _write(root, day, [("10:00:00", "runtime", early), ("11:00:00", "runtime", total)])
    assert ib_events.spans(day, root) == []  # runtime rows are not state changes
    [line] = ib_events.runtime_lines(day, root)
    assert "250 requests, 246 answered, 4 timed out" in line
    assert "throttled 2x" in line and "errors 162x3 322x1" in line and "(to 11:00:00, lost)" in line
    assert line in ib_events.report([day], root)
