"""Algos only manage positions they opened. Orders are tagged with who placed
them (IB orderRef), each algo keeps an ownership ledger of its own fills, and
restarts adopt only those — never a position placed by hand (dashboard,
Claude app via MCP) or by another algo. Also: MCP servers pick a free IB
client id instead of colliding."""

import asyncio
import time
from typing import ClassVar

import pytest

from conftest import api_request

# --- ownership ledger ---


def _ledger(owner="ttr"):
    from utils import OwnershipLedger

    return OwnershipLedger(owner)


def test_ledger_cap_is_idempotent_and_keeps_the_side(monkeypatch):
    """cap(): one of the algo's own stops sold part of a position, so it owns at most what is left.
    Unlike add() it can be applied after a sync already shrank the entry (no double count, no flip
    to the other side); it never grows an entry, and 0 drops it."""
    import utils

    ledger = _ledger()
    ledger.add("AAA", 10)
    ledger.add("BBB", -8)
    ledger.cap("AAA", 4)
    ledger.cap("AAA", 4)  # again: still 4, not -2
    ledger.cap("BBB", 3)  # a short stays short
    ledger.cap("CCC", 5)  # unknown: nothing added
    assert ledger.snapshot() == {"AAA": 4, "BBB": -3}
    ledger.cap("AAA", 9)  # never grows
    assert ledger.shares("AAA") == 4

    monkeypatch.setattr(utils.ledger, "OWNED_SETTLE_SECONDS", 0.0)
    ledger.sync({"AAA": {"symbol": "AAA", "position": 2}, "BBB": {"symbol": "BBB", "position": -3}})
    ledger.cap("AAA", 2)  # the sync got there first: unchanged
    assert ledger.snapshot() == {"AAA": 2, "BBB": -3}
    ledger.cap("AAA", 0)
    assert ledger.snapshot() == {"BBB": -3}
    assert _ledger().snapshot() == {"BBB": -3}, "must survive a restart"


def test_ledger_persists_shrinks_and_never_claims_manual_shares(monkeypatch):
    import utils

    ledger = _ledger()
    ledger.add("AAA", 10)
    ledger.add("BBB", -5)  # a short leg
    assert _ledger().snapshot() == {"AAA": 10, "BBB": -5}, "must survive a restart"

    # Fresh fills are protected while /positions/ catches up.
    ledger.sync({})
    assert ledger.snapshot() == {"AAA": 10, "BBB": -5}

    monkeypatch.setattr(utils.ledger, "OWNED_SETTLE_SECONDS", 0.0)
    positions = {
        "AAA": {"symbol": "AAA", "position": 25},  # 15 more bought by hand: still owns 10
        "BBB": {"symbol": "BBB", "position": -2},  # partly covered at the broker: shrink
    }
    ledger.sync(positions)
    assert ledger.snapshot() == {"AAA": 10, "BBB": -2}
    assert {s: p["position"] for s, p in ledger.owned(positions).items()} == {"AAA": 10, "BBB": -2}

    ledger.sync({"AAA": {"symbol": "AAA", "position": 25}})  # BBB flat: gone
    assert ledger.snapshot() == {"AAA": 10}
    ledger.add("AAA", -10)  # the algo sold its shares
    assert ledger.snapshot() == {}


def test_failed_positions_read_never_wipes_the_ledger(broker, monkeypatch):
    import utils

    monkeypatch.setattr(utils.ledger, "OWNED_SETTLE_SECONDS", 0.0)
    client = utils.BackendClient(lambda m: None, owner="ttr")
    client.http = broker.client()
    client.ledger.add("AAA", 10)

    async def broken_get(path, params=None):
        return None

    monkeypatch.setattr(client, "get", broken_get)
    assert asyncio.run(client.positions()) == {}
    assert client.ledger.snapshot() == {"AAA": 10}
    asyncio.run(client.aclose())


def test_algo_fills_are_recorded_and_tagged(broker):
    import utils

    client = utils.BackendClient(lambda m: None, owner="top_trade_rate")
    client.http = broker.client()
    assert client.headers == {"X-Order-Ref": "algo:top_trade_rate"}

    async def run():
        await client.buy_with_stop("AAA", 10, 20.0, 19.5)
        await client.fill_limit("AAA", "SELL", 4, 20.5)
        await client.aclose()

    asyncio.run(run())
    assert client.ledger.snapshot() == {"AAA": 6}
    assert {r.headers.get("x-order-ref") for r in broker.requests} == {"algo:top_trade_rate"}


@pytest.mark.parametrize(
    "module, cls, key",
    [
        ("top_trade_rate_algo", "TopTradeRateAlgo", "_reconcile_existing_positions"),
        ("opening_range_breakout_algo", "OpeningRangeBreakoutAlgo", "_reconcile"),
        ("vwap_reversion_algo", "VwapReversionAlgo", "_reconcile"),
        ("news_sentiment_algo", "NewsSentimentAlgo", "_reconcile"),
    ],
)
def test_restart_never_adopts_a_manual_position(broker, module, cls, key):
    """A long opened by hand (e.g. from the Claude app) in a symbol the algo
    trades must not be adopted: no stop placed, not tracked, not flattened."""
    mod = __import__(module)
    sym = (getattr(mod, "SYMBOLS", None) or ["NVDA"])[0]
    broker.positions[sym] = {"symbol": sym, "position": 12, "avgCost": 100.0, "marketPrice": 101.0}
    algo = getattr(mod, cls)()
    algo.backend.http = broker.client()

    async def run():
        await getattr(algo, key)()
        await algo.backend.aclose()

    asyncio.run(run())
    tracked = getattr(algo, "active_positions", None) or getattr(algo, "active", {})
    assert sym not in tracked and not broker.orders, f"{module} adopted a manual position"


def test_soxl_ignores_a_manual_soxl_position(broker):
    import soxl_soxs_momentum_algo as sx

    broker.positions["SOXL"] = {
        "symbol": "SOXL",
        "position": 30,
        "avgCost": 30.0,
        "marketPrice": 31.0,
    }
    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()

    async def run():
        assert await algo._current_holding() is None
        algo.backend.ledger.add("SOXL", 10)  # now it owns 10 of the 30
        holding = await algo._current_holding()
        assert holding is not None and holding.shares == 10
        await algo.backend.aclose()

    asyncio.run(run())


# --- order tags (IB orderRef) ---


def test_rest_orders_are_tagged_from_the_header(monkeypatch):
    from app.core.orders.order_tags import ORDER_REF
    from app.services.orders.order_service import order_service

    seen = []

    async def fake_market(symbol, action, quantity):
        seen.append(ORDER_REF.get())
        return {"ok": True}

    monkeypatch.setattr(order_service, "place_market_order", fake_market)
    body = {"symbol": "AAPL", "action": "BUY", "quantity": 1}
    api_request("POST", "/orders/market", json=body, headers={"X-Order-Ref": "algo:orb"})
    api_request(
        "POST", "/orders/market", json=body, headers={"X-Order-Ref": "manual:dash board<script>"}
    )
    api_request("POST", "/orders/market", json=body)
    assert seen == ["algo:orb", "manual:dashboardscript", None]


def test_tagged_stamps_the_order_only_when_untagged():
    from ib_async import MarketOrder

    from app.core.orders.order_tags import ORDER_REF, tagged

    token = ORDER_REF.set("manual:mcp")
    try:
        assert tagged(MarketOrder("BUY", 1)).orderRef == "manual:mcp"
        keep = MarketOrder("BUY", 1)
        keep.orderRef = "algo:orb"
        assert tagged(keep).orderRef == "algo:orb"
    finally:
        ORDER_REF.reset(token)


# --- client id pool ---


class _PoolIB:
    taken: ClassVar[set] = {101}
    attempts: ClassVar[list] = []

    def __init__(self):
        from eventkit import Event

        self.errorEvent = Event("errorEvent")
        self.disconnectedEvent = Event("disconnectedEvent")
        self.streamErrorEvent = Event("streamErrorEvent")
        self.execDetailsEvent = Event("execDetailsEvent")
        self.wrapper = None
        self._connected = False

    async def connectAsync(self, host, port, clientId, timeout):
        _PoolIB.attempts.append(clientId)
        if clientId in _PoolIB.taken:
            self.errorEvent.emit(-1, 326, "client id is already in use", None)
            await asyncio.sleep(30)  # real TWS: hangs until the timeout
        self._connected = True

    def isConnected(self):
        return self._connected

    def managedAccounts(self):
        return ["DU1"]

    def disconnect(self):
        self._connected = False

    def reqMarketDataType(self, t):
        pass


def test_connect_skips_client_ids_in_use_fast(monkeypatch):
    from app.core.ib import ib_connection as conn_mod

    _PoolIB.attempts = []
    monkeypatch.setattr(conn_mod, "IB", _PoolIB)
    monkeypatch.setattr(
        conn_mod,
        "get_connection_settings",
        lambda: {
            "mode": "paper_trading",
            "host": "h",
            "port": 1,
            "client_id": 101,
            "client_id_pool": 3,
        },
    )
    conn = conn_mod.IBConnection()
    t0 = time.monotonic()
    ib = asyncio.run(conn.connect())
    assert ib is not None and conn.client_id == 102 and _PoolIB.attempts == [101, 102]
    assert time.monotonic() - t0 < 2, "must not wait out the timeout on error 326"

    _PoolIB.taken = {101, 102, 103}
    _PoolIB.attempts = []
    assert asyncio.run(conn_mod.IBConnection().connect()) is None
    assert _PoolIB.attempts == [101, 102, 103]
    _PoolIB.taken = {101}


class _DisclaimerIB(_PoolIB):
    async def connectAsync(self, host, port, clientId, timeout):
        self.errorEvent.emit(
            -1, 10141, "Paper trading disclaimer must first be accepted for API connection.", None
        )
        raise TimeoutError()


def test_a_refused_connection_says_why_and_what_to_do(monkeypatch):
    from app.core.ib import ib_connection as conn_mod

    settings = {
        "mode": "paper_trading",
        "host": "h",
        "port": 1,
        "client_id": 1,
        "client_id_pool": 1,
    }
    monkeypatch.setattr(conn_mod, "get_connection_settings", lambda: settings)
    monkeypatch.setattr(conn_mod, "IB", _DisclaimerIB)
    conn = conn_mod.IBConnection()
    assert asyncio.run(conn.connect()) is None
    err = conn.connect_error
    assert err["code"] == 10141 and "disclaimer" in err["hint"] and "disclaimer" in err["message"]

    # every id in use: named as such
    _PoolIB.taken = {1}
    monkeypatch.setattr(conn_mod, "IB", _PoolIB)
    assert asyncio.run(conn.connect()) is None
    assert conn.connect_error["code"] == 326 and "IB_CLIENT_ID_POOL" in conn.connect_error["hint"]

    # connected: cleared
    _PoolIB.taken = {101}
    assert asyncio.run(conn.connect()) is not None and conn.connect_error is None


# --- MCP ---


def test_mcp_get_status_reports_algo_owned_symbols(tmp_path, monkeypatch):
    import json

    import mcp_server
    from app.services.algos import algo_service as algo_mod
    from app.services.algos.algo_service import AlgoService

    (tmp_path / "top_trade_rate.owned.json").write_text(
        json.dumps({"NVDA": {"shares": 9, "updated": 1}})
    )
    monkeypatch.setattr(mcp_server, "algo_service", AlgoService(log_dir=str(tmp_path)))
    status = json.loads(asyncio.run(mcp_server.get_status()))
    assert status["algo_owned_symbols"] == {"NVDA": ["Top Trade Rate"]}
    assert status["algos"][0]["owned"] == {"NVDA": 9.0}
    assert {"connection", "market_data", "session"} <= set(status)
    assert algo_mod  # module import for monkeypatch target sanity


def test_mcp_get_status_says_why_tws_refused_the_connection(monkeypatch):
    import json

    import mcp_server

    err = {"code": 10141, "message": "Paper trading disclaimer must first be accepted",
           "hint": "accept the paper-trading disclaimer in TWS", "at": 1.0}  # fmt: skip
    conn = mcp_server.ib_connection
    monkeypatch.setattr(type(conn), "connected", property(lambda self: False))
    monkeypatch.setattr(conn, "connect_error", err)
    status = json.loads(asyncio.run(mcp_server.get_status()))
    assert status["connection"]["connect_error"]["code"] == 10141
    assert "disclaimer" in status["connection"]["connect_error"]["hint"]


def test_mcp_get_status_reports_its_own_ib_runtime(monkeypatch):
    import json

    import mcp_server

    conn = mcp_server.ib_connection
    seen = {"requests": {"timed_out": 2}, "errors": {"162": 1}}
    monkeypatch.setattr(conn, "runtime_status", lambda: seen)
    status = json.loads(asyncio.run(mcp_server.get_status()))
    assert status["ib_runtime"] == seen


def test_mcp_get_status_reports_the_tws_api_version(monkeypatch):
    import json
    from types import SimpleNamespace

    import mcp_server

    conn = mcp_server.ib_connection
    monkeypatch.setattr(type(conn), "connected", property(lambda self: True))
    ib = SimpleNamespace(client=SimpleNamespace(serverVersion=lambda: 228))
    monkeypatch.setattr(conn, "ib", ib, raising=False)
    monkeypatch.setattr(conn, "runtime_status", lambda: {})
    monkeypatch.setattr(mcp_server, "algo_service", SimpleNamespace(list_algos=lambda: []))
    status = json.loads(asyncio.run(mcp_server.get_status()))
    assert status["connection"]["server_version"] == 228
    # an ib_async without serverVersion reads as unknown, never as a failed status
    monkeypatch.setattr(conn, "ib", SimpleNamespace(client=SimpleNamespace()), raising=False)
    assert json.loads(asyncio.run(mcp_server.get_status()))["connection"]["server_version"] is None
    # disconnected: the old session's version is not reported
    monkeypatch.setattr(conn, "ib", ib, raising=False)
    monkeypatch.setattr(type(conn), "connected", property(lambda self: False))
    assert json.loads(asyncio.run(mcp_server.get_status()))["connection"]["server_version"] is None


def test_mcp_orders_are_tagged_manual(monkeypatch):
    import mcp_server
    from app.core.orders.order_tags import ORDER_REF

    seen = []

    async def fake_market(symbol, action, quantity):
        seen.append(ORDER_REF.get())
        return {"ok": True}

    monkeypatch.setattr(mcp_server.order_service, "place_market_order", fake_market)
    asyncio.run(mcp_server.place_market_order("aapl", "buy", 1))
    assert seen == ["manual:mcp"] and ORDER_REF.get() is None  # reset after the call
