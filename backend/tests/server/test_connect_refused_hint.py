"""A refused connection (TWS not listening: not running, waiting for a login, API off) gets a hint the alert can act
on, though IB sends no code for it (2026-12-06 23:45: the alert said only "ConnectionRefusedError")."""

from app.core.ib.ib_connection import REFUSED_HINT, IBConnection


def test_a_refused_connection_carries_the_login_hint():
    conn = IBConnection()
    conn._record_connect_error([(None, "ConnectionRefusedError: [Errno 61] Connection refused")])
    assert conn.connect_error["code"] is None and conn.connect_error["hint"] == REFUSED_HINT
    assert "waiting for a login" in REFUSED_HINT

    conn._record_connect_error([(None, "TimeoutError")])  # another failure: no guessed hint
    assert conn.connect_error["hint"] is None


def test_the_alert_carries_it_without_a_fake_error_code():
    from tools import discord_notifier as mod

    conn = IBConnection()
    conn._record_connect_error([(None, "ConnectionRefusedError: [Errno 61] Connection refused")])
    found = mod.health_alerts({"ib_connected": False, "connect_error": conn.connect_error}, 0.0)
    assert found["tws"] == f"🔴 TWS / IB Gateway disconnected — {REFUSED_HINT}"
