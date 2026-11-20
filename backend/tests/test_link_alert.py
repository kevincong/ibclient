"""Link-down tracking (ib_connection.link_down_since) and the outage alert."""

import asyncio
from types import SimpleNamespace

from app.core import ib_connection as ibc
from app.core.ib_connection import IBConnection
from app.services import data_feed, link_alert


def _conn(monkeypatch, connected: bool) -> IBConnection:
    conn = IBConnection()
    monkeypatch.setattr(IBConnection, "connected", property(lambda self: connected))
    monkeypatch.setattr(link_alert, "ib_connection", conn)
    monkeypatch.setattr(data_feed, "ib_connection", conn)
    return conn


def test_link_down_since_follows_disconnect_and_server_loss(monkeypatch):
    monkeypatch.setattr(ibc.time, "time", lambda: 1000.0)
    conn = _conn(monkeypatch, connected=True)
    conn._schedule_reconnect = lambda: None
    assert conn.link_down_since is None

    conn._on_disconnected()
    assert conn.link_down_since == 1000.0
    monkeypatch.setattr(ibc.time, "time", lambda: 1100.0)
    conn._on_disconnected()  # a second drop doesn't restart the clock
    assert conn.link_down_since == 1000.0

    conn.link_down_since = None
    conn._on_error(-1, ibc.ERR_SERVER_LOST, "connectivity lost", None)
    assert conn.link_down_since == 1100.0 and not conn.server_connected
    conn._on_error(-1, ibc.ERR_SERVER_RESTORED, "restored", None)
    assert conn.link_down_since is None and conn.server_connected


def test_server_restored_while_tws_down_keeps_the_outage(monkeypatch):
    conn = _conn(monkeypatch, connected=False)
    conn.link_down_since = 5.0
    conn._on_error(-1, ibc.ERR_SERVER_RESTORED, "restored", None)
    assert conn.link_down_since == 5.0


def test_intended_disconnect_is_not_an_outage(monkeypatch):
    conn = _conn(monkeypatch, connected=True)
    conn._closing = True
    conn._on_disconnected()
    assert conn.link_down_since is None


def test_health_reports_link_down_since(monkeypatch):
    conn = _conn(monkeypatch, connected=False)
    conn.link_down_since = 1_763_650_800.0  # 2025-11-20 10:00 ET
    md = data_feed.market_data_status()
    assert md["blocked"] == ["tws"] and md["link_down_since"] == "2025-11-20T10:00:00-05:00"

    monkeypatch.setattr(IBConnection, "connected", property(lambda self: True))
    monkeypatch.setattr(conn, "ib", SimpleNamespace(), raising=False)
    conn.server_connected = True
    assert data_feed.market_data_status()["link_down_since"] is None


def test_alert_once_per_outage_after_the_delay_and_on_recovery(monkeypatch):
    conn = _conn(monkeypatch, connected=False)
    sent = []

    async def notify(title, msg):
        sent.append(msg)

    alert = link_alert.LinkAlert(notify, after_s=600)

    async def scenario():
        assert await alert.check(now=100) is None  # linked
        conn.link_down_since = 100.0
        assert await alert.check(now=600) is None  # 8 min: not yet
        msg = await alert.check(now=760)
        assert msg.startswith("The backend is not connected to TWS for 11 min")
        assert await alert.check(now=2000) is None  # once per outage
        conn.link_down_since = None
        assert await alert.check(now=2500) == "Link to IB restored after 40 min."
        assert await alert.check(now=2600) is None
        # A short blip never alerts, nor its recovery.
        conn.link_down_since = 3000.0
        assert await alert.check(now=3100) is None
        conn.link_down_since = None
        assert await alert.check(now=3200) is None

    asyncio.run(scenario())
    assert len(sent) == 2


def test_alert_names_an_ib_server_outage(monkeypatch):
    conn = _conn(monkeypatch, connected=True)
    conn.link_down_since = 0.0

    async def notify(title, msg):
        pass

    msg = asyncio.run(link_alert.LinkAlert(notify, after_s=60).check(now=120))
    assert msg.startswith("TWS has lost its connection to IB's servers for 2 min")


def test_alert_setting(monkeypatch):
    monkeypatch.delenv("IB_LINK_ALERT_MINUTES", raising=False)
    assert link_alert.alert_after_seconds() == 600
    monkeypatch.setenv("IB_LINK_ALERT_MINUTES", "0")
    assert link_alert.alert_after_seconds() == 0
    monkeypatch.setenv("IB_LINK_ALERT_MINUTES", "junk")
    assert link_alert.alert_after_seconds() == 600


def test_applescript_quoting():
    assert link_alert._quote('say "hi" \\ bye') == '"say \\"hi\\" \\\\ bye"'
