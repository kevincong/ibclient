"""Core backend behavior: session calendar, error-to-status mapping, input
normalization/validation, the health report, IB auto-reconnect, and the MCP
server's tool wiring."""

import asyncio
from datetime import datetime
from typing import ClassVar

import pytest
from eventkit import Event

from app.core import market_calendar as mc
from app.core.ib import ib_connection as conn_mod
from app.services.market.market_service import market_service
from app.services.market.watchlist_service import watchlist_service
from app.services.orders.order_service import order_service
from conftest import api_request


def ny(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=mc.NY)


def test_session_calendar():
    # Regular Thursday.
    assert mc.session(ny(2026, 10, 29, 3, 59)) == "OVERNIGHT"
    assert mc.session(ny(2026, 10, 29, 4, 0)) == "EXT"
    assert mc.session(ny(2026, 10, 29, 9, 30)) == "RTH"
    assert mc.session(ny(2026, 10, 29, 16, 0)) == "EXT"
    assert mc.session(ny(2026, 10, 29, 20, 0)) == "OVERNIGHT"
    # Weekend: Friday night through Sunday 20:00 closed; Sunday night trades.
    assert mc.session(ny(2026, 10, 30, 20, 0)) == "CLOSED"
    assert mc.session(ny(2026, 10, 31, 12, 0)) == "CLOSED"
    assert mc.session(ny(2026, 11, 1, 19, 59)) == "CLOSED"
    assert mc.session(ny(2026, 11, 1, 20, 0)) == "OVERNIGHT"
    # Thanksgiving: closed all day, and the night before it too.
    assert mc.session(ny(2026, 11, 25, 20, 30)) == "CLOSED"
    assert mc.session(ny(2026, 11, 26, 11, 0)) == "CLOSED"
    assert mc.session(ny(2026, 11, 26, 20, 0)) == "OVERNIGHT"
    # Day after Thanksgiving: 13:00 early close, extended hours until 17:00.
    assert mc.session(ny(2026, 11, 27, 12, 59)) == "RTH"
    assert mc.session(ny(2026, 11, 27, 13, 0)) == "EXT"
    assert mc.session(ny(2026, 11, 27, 17, 0)) == "CLOSED"
    assert not mc.is_rth(ny(2026, 11, 26, 11, 0))


def test_algo_order_flags(monkeypatch):
    import utils
    from app.core.orders import routing
    from utils import market_hours

    # before IBKR's 2026-12-06 overnight venue change (after it: test_routing.py)
    monkeypatch.setattr(market_hours, "now_ny", lambda: datetime(2026, 12, 4, 2, 0, tzinfo=mc.NY))
    monkeypatch.setattr(routing, "PINNED_VENUE", None)
    assert utils.order_flags("RTH")["outside_rth"] is False
    assert utils.order_flags("EXT") == {
        "outside_rth": True,
        "tif": "DAY",
        "exchange": "SMART",
    }
    assert utils.order_flags("OVERNIGHT")["exchange"] == "OVERNIGHT"


def test_not_connected_maps_to_503_envelope():
    response = api_request("GET", "/positions/")
    assert response.status_code == 503
    assert response.json()["success"] is False
    assert "Not connected" in response.json()["detail"]


def test_unexpected_error_maps_to_500_envelope(monkeypatch):
    async def boom(limit=20):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(watchlist_service, "get_most_active", boom)
    response = api_request("GET", "/watchlist/most-active")
    assert response.status_code == 500
    assert response.json() == {"success": False, "detail": "kaboom"}


def test_order_input_is_normalized_and_validated(monkeypatch):
    calls = []

    async def fake_market(symbol, action, quantity):
        calls.append((symbol, action, quantity))
        return {"orderId": 1}

    monkeypatch.setattr(order_service, "place_market_order", fake_market)

    ok = api_request(
        "POST", "/orders/market", json={"symbol": " aapl", "action": "buy", "quantity": 3}
    )
    assert ok.status_code == 200 and calls == [("AAPL", "BUY", 3)]

    bad = api_request(
        "POST", "/orders/market", json={"symbol": "AAPL", "action": "HOLD", "quantity": 3}
    )
    assert bad.status_code == 422 and len(calls) == 1


def test_watchlist_uses_standard_envelope(monkeypatch):
    monkeypatch.setattr(watchlist_service, "get_watchlist", lambda name: [])
    missing = api_request("GET", "/watchlist/nope")
    assert missing.status_code == 404 and missing.json()["success"] is False

    async def scan(limit=20):
        return ["NVDA", "TSLA"]

    monkeypatch.setattr(watchlist_service, "get_top_trade_rate", scan)
    body = api_request("GET", "/watchlist/top-trade-rate").json()
    assert body == {
        "success": True,
        "data": {"name": "top-trade-rate", "symbols": ["NVDA", "TSLA"]},
    }


def test_health_reports_ib_connection():
    body = api_request("GET", "/health").json()
    assert body["ib_connected"] is False and body["status"] == "degraded"


class FakeConnIB:
    """Stand-in for ib_async.IB: ``attempts`` scripts each connect's outcome."""

    attempts: ClassVar[list] = []
    instances: ClassVar[list] = []
    accounts: ClassVar[list] = ["DU1"]

    def __init__(self):
        self.up = False
        self.disconnectedEvent = Event()
        self.errorEvent = Event()
        self.streamErrorEvent = Event()
        self.execDetailsEvent = Event()
        FakeConnIB.instances.append(self)

    async def connectAsync(self, **kwargs):
        if not FakeConnIB.attempts.pop(0):
            raise ConnectionRefusedError("TWS down")
        self.up = True

    def isConnected(self):
        return self.up

    def disconnect(self):
        self.up = False

    def reqMarketDataType(self, kind):
        pass

    def managedAccounts(self):
        return list(FakeConnIB.accounts)

    def drop(self):
        """Simulate TWS going away (restart / nightly reset)."""
        self.up = False
        self.disconnectedEvent.emit()


def test_reconnects_after_startup_failure_and_after_drop(monkeypatch):
    """TWS down at startup -> retried with backoff until it comes up; a later
    drop schedules another reconnect without a backend restart."""
    monkeypatch.setattr(conn_mod, "IB", FakeConnIB)
    monkeypatch.setattr(conn_mod, "RECONNECT_DELAY_MIN", 0.01)
    FakeConnIB.instances = []
    FakeConnIB.attempts = [False, False, True, True]
    conn = conn_mod.IBConnection()

    async def until_connected():
        for _ in range(200):
            if conn.connected:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("never reconnected")

    async def run():
        await conn.start()
        assert not conn.connected
        await until_connected()
        assert len(FakeConnIB.instances) == 3  # two failures, then success

        conn.ib.drop()
        assert not conn.connected
        await until_connected()
        assert len(FakeConnIB.instances) == 4
        await conn.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize(
    "accounts, mode",
    [(["DU1"], "paper_trading"), (["DU1", "DU2"], "paper_trading"), (["U1"], "live_trading"),
     (["DU1", "U1"], "live_trading"), ([], None)],
)  # fmt: skip
def test_account_mode_is_read_from_the_accounts(accounts, mode):
    assert conn_mod.account_mode(accounts) == mode


def test_mode_is_the_logged_in_accounts_not_the_config_label(monkeypatch, caplog):
    """IB_PORT=7496 (TWS live) with IB_MODE unset connected under the paper config section and
    /health said paper_trading: top trade rate's daily loss limit went off on a live account."""
    monkeypatch.setattr(conn_mod, "IB", FakeConnIB)
    monkeypatch.setattr(
        conn_mod,
        "get_connection_settings",
        lambda: {
            "mode": "paper_trading",
            "client_id": 1,
            "client_id_pool": 1,
            "host": "x",
            "port": 7496,
        },
    )
    FakeConnIB.instances, FakeConnIB.attempts, FakeConnIB.accounts = [], [True, True], ["U1"]
    conn = conn_mod.IBConnection()

    async def run():
        await conn.connect()
        assert conn.mode == "live_trading"
        await conn.disconnect()
        FakeConnIB.accounts = ["DU1"]
        await conn.connect()
        assert conn.mode == "paper_trading"
        await conn.disconnect()

    try:
        with caplog.at_level("WARNING"):
            asyncio.run(run())
    finally:
        FakeConnIB.accounts = ["DU1"]
    warned = [r.getMessage() for r in caplog.records if "config says" in r.getMessage()]
    assert warned == [
        "config says paper_trading, but TWS's 1 account(s) say live_trading: reporting that"
    ]


def test_mcp_server_registers_tools_and_calls_services(monkeypatch):
    """Catches SDK API breaks (the mcp 2.x rename) and tool/service drift."""
    import mcp_server

    tools = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert {
        "get_positions",
        "get_stock_price",
        "get_quote",
        "get_pnl",
        "place_market_order",
        "place_limit_order",
        "place_quick_order",
        "place_bracket_order",
        "cancel_order",
        "cancel_all_orders",
        "get_open_orders",
        "get_order_status",
        "get_executions",
        "close_position",
        "close_all_positions",
        "get_top_trade_rate",
    } <= tools

    async def price(symbol):
        assert symbol == "AAPL"
        return 123.45

    monkeypatch.setattr(market_service, "get_price", price)
    result = asyncio.run(mcp_server.mcp.call_tool("get_stock_price", {"symbol": "aapl"}))
    assert "123.45" in str(result)


def test_mcp_server_validates_input_and_uses_offset_client_id(monkeypatch):
    import mcp_server
    from app.core.config import get_connection_settings

    calls = []

    async def fake_market(symbol, action, quantity):
        calls.append((symbol, action, quantity))
        return {"orderId": 1}

    monkeypatch.setattr(order_service, "place_market_order", fake_market)

    ok = asyncio.run(
        mcp_server.mcp.call_tool(
            "place_market_order", {"symbol": " aapl", "action": "buy", "quantity": 2}
        )
    )
    assert calls == [("AAPL", "BUY", 2)] and "orderId" in str(ok)

    bad = asyncio.run(
        mcp_server.mcp.call_tool(
            "place_market_order", {"symbol": "AAPL", "action": "HOLD", "quantity": 2}
        )
    )
    assert "invalid input" in str(bad) and len(calls) == 1

    # Importing mcp_server set the offset: its IB client id differs from the backend's.
    monkeypatch.delenv("IB_CLIENT_ID", raising=False)
    monkeypatch.setenv("IB_CLIENT_ID_OFFSET", "100")
    from app.core import config

    expected = config.load_config()[get_connection_settings()["mode"]]["client_id"] + 100
    assert get_connection_settings()["client_id"] == expected
