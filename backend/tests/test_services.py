"""Service-layer tests for position closing and order fill-waiting, run
against a minimal fake IB (no TWS needed)."""
import asyncio
from types import SimpleNamespace

import pytest
from ib_async import Option, Stock
from ib_async.order import OrderStatus

from app.core.contracts import contracts
from app.core.errors import MarketDataError, NotFoundError
from app.core.ib_connection import ib_connection
from app.services import order_service as order_mod
from app.services import position_service as position_mod
from app.services.market_service import market_service
from app.services.order_service import order_service
from app.services.position_service import position_service


class FakeTrade:
    def __init__(self, contract, order, status="Submitted"):
        self.contract = contract
        self.order = order
        self.orderStatus = SimpleNamespace(status=status, filled=0, avgFillPrice=0.0)

    def isDone(self):
        return self.orderStatus.status in OrderStatus.DoneStates


class FakeIB:
    def __init__(self, positions):
        self._positions = positions
        self.placed = []
        self.next_status = "Submitted"

    def positions(self):
        return self._positions

    def placeOrder(self, contract, order):
        order.orderId = len(self.placed) + 1
        self.placed.append((contract, order))
        return FakeTrade(contract, order, self.next_status)


def _pos(contract, qty, account="DU1"):
    return SimpleNamespace(account=account, contract=contract, position=qty, avgCost=0.0)


@pytest.fixture
def fake_ib(monkeypatch):
    def install(positions, session="RTH"):
        ib = FakeIB(positions)
        monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
        monkeypatch.setattr(position_mod, "_current_session", lambda: session)
        return ib
    return install


def test_close_position_ignores_options_on_same_symbol(fake_ib):
    """An AAPL option must not be closed as AAPL stock (that would open a
    naked stock position); with no stock position it's 'not found'."""
    opt = Option("AAPL", "20261218", 200, "C", "SMART", conId=999)
    ib = fake_ib([_pos(opt, 2)])

    with pytest.raises(NotFoundError, match="No stock position"):
        asyncio.run(position_service.close_position("AAPL"))
    assert ib.placed == []


def test_close_position_uses_position_contract_and_account(fake_ib):
    stock = Stock("AAPL", "", "USD", conId=265598, primaryExchange="NASDAQ")
    opt = Option("AAPL", "20261218", 200, "C", "SMART", conId=999)
    ib = fake_ib([_pos(opt, 2), _pos(stock, 10, account="U2")])

    result = asyncio.run(position_service.close_position("AAPL"))

    contract, order = ib.placed[0]
    assert contract.conId == 265598 and contract.exchange == "SMART"
    assert stock.exchange == "", "ib_async's position contract was mutated"
    assert order.action == "SELL" and order.totalQuantity == 10
    assert order.account == "U2"
    assert result["orderType"] == "MARKET"


def test_close_all_continues_past_a_failure(fake_ib, monkeypatch):
    """Outside RTH, a symbol that can't be quoted is reported and skipped;
    the remaining positions still get closed, priced off the touch (ask for
    a buy-to-cover). Non-stock positions are left alone."""
    bad = Stock("BAD", "", "USD", conId=1)
    good = Stock("GOOD", "", "USD", conId=2)
    opt = Option("GOOD", "20261218", 50, "P", "SMART", conId=3)
    ib = fake_ib([_pos(bad, 5), _pos(opt, 1), _pos(good, -3)], session="EXT")

    async def quote(contract):
        if contract.symbol == "BAD":
            raise MarketDataError("Could not get price for BAD")
        return {"symbol": contract.symbol, "bid": 99.0, "ask": 100.0,
                "last": 99.5, "spread_pct": 0.01}
    monkeypatch.setattr(market_service, "get_contract_quote", quote)

    results = asyncio.run(position_service.close_all_positions())

    assert [r["symbol"] for r in results] == ["BAD", "GOOD"]
    assert results[0]["status"] == "Error" and "BAD" in results[0]["error"]
    assert len(ib.placed) == 1
    contract, order = ib.placed[0]
    assert contract.conId == 2 and contract.exchange == "SMART"
    assert order.action == "BUY" and order.lmtPrice == 100.5 and order.outsideRth


def test_close_overnight_routes_to_overnight_venue(fake_ib, monkeypatch):
    """In the overnight session the closing limit goes to the OVERNIGHT venue
    and a sell is priced off the bid."""
    stock = Stock("TSLA", "", "USD", conId=7)
    ib = fake_ib([_pos(stock, 4)], session="OVERNIGHT")

    async def quote(contract):
        return {"symbol": "TSLA", "bid": 200.0, "ask": 201.0, "last": 200.5,
                "spread_pct": 0.005}
    monkeypatch.setattr(market_service, "get_contract_quote", quote)

    result = asyncio.run(position_service.close_position("TSLA"))

    contract, order = ib.placed[0]
    assert contract.exchange == "OVERNIGHT" and result["exchange"] == "OVERNIGHT"
    assert order.action == "SELL" and order.lmtPrice == 199.0 and order.outsideRth


def test_wait_fill_returns_immediately_on_rejection(fake_ib, monkeypatch):
    """A rejected order goes 'Inactive'; wait_fill must not block until the
    20s timeout."""
    ib = fake_ib([])
    ib.next_status = "Inactive"

    async def contract(symbol, exchange="SMART"):
        return Stock(symbol, exchange, "USD", conId=1)
    monkeypatch.setattr(contracts, "stock", contract)
    monkeypatch.setattr(order_mod, "WAIT_FILL_TIMEOUT", 2.0)

    async def run():
        loop = asyncio.get_running_loop()
        start = loop.time()
        result = await order_service.place_limit_order(
            "AAPL", "BUY", 1, 100.0, wait_fill=True)
        return result, loop.time() - start

    result, elapsed = asyncio.run(run())
    assert result["status"] == "Inactive"
    assert elapsed < 0.5
