"""Service-layer tests for order placement, position closing and order
fill-waiting, run against a minimal fake IB (no TWS needed)."""

import asyncio
import contextlib
import math
from datetime import datetime
from types import SimpleNamespace

import pytest
from eventkit import Event
from ib_async import Option, Stock
from ib_async.order import OrderStatus

from app.core.errors import BadRequestError, MarketDataError, NotFoundError
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection
from app.core.market_calendar import NY
from app.core.orders import routing
from app.services.market.market_service import market_service
from app.services.orders import order_service as order_mod
from app.services.orders import position_service as position_mod
from app.services.orders.order_service import order_service
from app.services.orders.position_service import position_service


class FakeTrade:
    def __init__(self, contract, order, status="Submitted"):
        self.contract = contract
        self.order = order
        self.serverOrder = None  # TWS's copy, once it echoes the order
        self.filledEvent = Event("filledEvent")
        self.orderStatus = SimpleNamespace(status=status, filled=0, avgFillPrice=0.0)

    def isDone(self):
        return self.orderStatus.status in OrderStatus.DoneStates


class FakeIB:
    def __init__(self, positions):
        self._positions = positions
        self.placed = []
        self.resting = []  # FakeTrades already working at the broker
        self.cancelled = []
        self.next_status = "Submitted"
        self.on_cancel = None  # hook to simulate a fill racing the cancel

    def positions(self):
        return self._positions

    def fills(self):
        return []

    def placeOrder(self, contract, order):
        order.orderId = len(self.placed) + 1
        self.placed.append((contract, order))
        return FakeTrade(contract, order, self.next_status)

    async def reqAllOpenOrdersAsync(self):
        return [t.order for t in self.resting]

    def openTrades(self):
        return [t for t in self.resting if not t.isDone()]

    def cancelOrder(self, order):
        self.cancelled.append(order.orderId)
        trade = next(t for t in self.resting if t.order is order)
        trade.orderStatus.status = "Cancelled"
        if self.on_cancel:
            self.on_cancel(trade)


def _pos(contract, qty, account="DU1"):
    return SimpleNamespace(account=account, contract=contract, position=qty, avgCost=0.0)


@pytest.fixture
def fake_ib(monkeypatch):
    def install(positions, session="RTH", now="2026-12-03 23:00"):
        ib = FakeIB(positions)
        monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
        monkeypatch.setattr(position_mod, "_current_session", lambda: session)
        monkeypatch.setattr(order_mod, "_current_session", lambda: session)
        # Routing reads the clock (IBKR drops its OVERNIGHT venue on 2026-12-06): pin it.
        monkeypatch.setattr(
            routing, "now_ny", lambda: datetime.fromisoformat(now).replace(tzinfo=NY)
        )
        monkeypatch.setattr(routing, "PINNED_VENUE", None)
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
        return {
            "symbol": contract.symbol,
            "bid": 99.0,
            "ask": 100.0,
            "last": 99.5,
            "spread_pct": 0.01,
        }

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

    quoted = []

    async def quote(contract):
        quoted.append(contract.exchange)
        return {"symbol": "TSLA", "bid": 200.0, "ask": 201.0, "last": 200.5, "spread_pct": 0.005}

    monkeypatch.setattr(market_service, "get_contract_quote", quote)

    result = asyncio.run(position_service.close_position("TSLA"))

    # Priced off the SMART quote (OVERNIGHT-exchange data needs its own
    # subscription), routed to the OVERNIGHT venue.
    assert quoted == ["SMART"]
    contract, order = ib.placed[0]
    assert contract.exchange == "OVERNIGHT" and result["exchange"] == "OVERNIGHT"
    assert order.action == "SELL" and order.lmtPrice == 199.0 and order.outsideRth


def test_close_overnight_follows_the_venue_setting(fake_ib, monkeypatch):
    """IB_OVERNIGHT_VENUE=SMART (app/core/orders/routing.py) sends the overnight close through SMART."""
    stock = Stock("TSLA", "", "USD", conId=7)
    ib = fake_ib([_pos(stock, 4)], session="OVERNIGHT")

    async def quote(contract):
        return {"symbol": "TSLA", "bid": 200.0, "ask": 201.0, "last": 200.5, "spread_pct": 0.005}

    monkeypatch.setattr(market_service, "get_contract_quote", quote)
    monkeypatch.setattr(routing, "PINNED_VENUE", "SMART")
    result = asyncio.run(position_service.close_position("TSLA"))
    contract, order = ib.placed[0]
    assert contract.exchange == "SMART" and result["exchange"] == "SMART" and order.outsideRth


@pytest.mark.parametrize(
    "now, exchange, early",
    [
        ("2026-12-03 20:30", "OVERNIGHT", False),  # before IBKR drops OVERNIGHT
        ("2026-12-07 23:00", "SMART", False),  # after: SMART, the exchanges trade it
        ("2026-12-07 20:30", "SMART", True),  # the exchanges' pause: IBKR's EARLY session
    ],
)
def test_overnight_close_after_the_cutover_goes_smart_with_early(
    fake_ib, monkeypatch, now, exchange, early
):
    """IBKR rejects orders sent to OVERNIGHT from 2026-12-06; SMART carries the overnight
    session, and 20:00-21:00 trades only with includeEarly (TWS 10.53 release notes)."""
    stock = Stock("TSLA", "", "USD", conId=7)
    ib = fake_ib([_pos(stock, 4)], session="OVERNIGHT", now=now)

    async def quote(contract):
        return {"symbol": "TSLA", "bid": 200.0, "ask": 201.0, "last": 200.5, "spread_pct": 0.005}

    monkeypatch.setattr(market_service, "get_contract_quote", quote)
    monkeypatch.setattr(routing, "EARLY_ENABLED", True)
    result = asyncio.run(position_service.close_position("TSLA"))
    contract, order = ib.placed[0]
    assert contract.exchange == exchange == result["exchange"]
    assert order.outsideRth and order.includeEarly is early


def test_limit_order_in_the_pause_hour_carries_include_early(fake_ib, stub_contracts, monkeypatch):
    """An algo's overnight limit (order_flags: SMART + outside_rth after the cutover)."""
    ib = fake_ib([], session="OVERNIGHT", now="2026-12-07 20:15")
    monkeypatch.setattr(routing, "EARLY_ENABLED", True)

    async def run():
        await order_service.place_limit_order(
            "AAPL", "BUY", 1, 150.0, outside_rth=True, exchange="SMART"
        )
        await order_service.place_limit_order("AAPL", "BUY", 1, 150.0)  # RTH-style: never

    asyncio.run(run())
    (_, night), (_, day) = ib.placed
    assert night.includeEarly is True and day.includeEarly is False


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
        result = await order_service.place_limit_order("AAPL", "BUY", 1, 100.0, wait_fill=True)
        return result, loop.time() - start

    result, elapsed = asyncio.run(run())
    assert result["status"] == "Inactive"
    assert elapsed < 0.5


@pytest.fixture
def stub_contracts(monkeypatch):
    async def contract(symbol, exchange="SMART"):
        return Stock(symbol, exchange, "USD", conId=1)

    monkeypatch.setattr(contracts, "stock", contract)


def test_order_types_map_to_ib_orders(fake_ib, stub_contracts):
    ib = fake_ib([])

    async def run():
        await order_service.place_market_order("AAPL", "BUY", 5)
        await order_service.place_limit_order(
            "AAPL", "SELL", 5, 150.0, outside_rth=True, exchange="OVERNIGHT"
        )
        await order_service.place_stop_order("AAPL", "SELL", 5, 140.0)
        return await order_service.place_trailing_stop_order(
            "AAPL", "SELL", 5, 2.0, stop_price=145.0
        )

    trail = asyncio.run(run())

    (_, mkt), (lmt_contract, lmt), (_, stp), (_, trl) = ib.placed
    assert (mkt.orderType, mkt.action, mkt.totalQuantity) == ("MKT", "BUY", 5)
    assert lmt.orderType == "LMT" and lmt.lmtPrice == 150.0 and lmt.outsideRth
    assert lmt_contract.exchange == "OVERNIGHT"
    assert stp.orderType == "STP" and stp.auxPrice == 140.0
    assert trl.orderType == "TRAIL" and trl.trailingPercent == 2.0
    assert trl.trailStopPrice == 145.0
    assert trail["orderId"] == 4 and trail["orderType"] == "TRAIL"


@pytest.mark.parametrize(
    "held, action, shortable, qty, kind",
    [
        (0, "BUY", True, 5, "new"),  # $500 / $100 = 5 shares
        (0, "SELL", True, 5, "new_short"),
        (3, "SELL", True, 8, "reverse"),  # exit 3 + open 5 short
        (3, "SELL", False, 3, "exit_only"),  # can't short: just exit
        (-2, "BUY", True, 7, "reverse"),
    ],
)
def test_quick_order_sizing_and_direction(
    fake_ib, stub_contracts, monkeypatch, held, action, shortable, qty, kind
):
    stock = Stock("AAPL", "", "USD", conId=1)
    ib = fake_ib([_pos(stock, held)] if held else [])
    monkeypatch.setattr(order_mod, "get_quick_order_amount", lambda: 500)

    async def price(contract):
        return 100.0

    async def is_shortable(contract):
        return shortable

    monkeypatch.setattr(market_service, "get_contract_price", price)
    monkeypatch.setattr(market_service, "is_shortable", is_shortable)

    result = asyncio.run(order_service.place_quick_order("AAPL", action))

    assert result["orders"][0]["type"] == kind
    _, order = ib.placed[0]
    assert order.orderType == "MKT" and order.action == action
    assert order.totalQuantity == qty


@pytest.mark.parametrize(
    "session, action, exchange, limit",
    [
        ("EXT", "BUY", "SMART", 100.5),  # off the ask, 0.5% through
        ("EXT", "SELL", "SMART", 98.5),  # off the bid
        ("OVERNIGHT", "BUY", "OVERNIGHT", 100.5),
        ("CLOSED", "BUY", "SMART", 100.5),  # queues for the next session as a limit
    ],
)
def test_quick_order_outside_rth_is_a_marketable_limit(
    fake_ib, stub_contracts, monkeypatch, session, action, exchange, limit
):
    """A market order sent outside RTH rests until the open (seen 2026-12-02 17:34 from
    the dashboard): outside RTH the quick order is a marketable limit off the touch,
    routed and priced as a close is."""
    ib = fake_ib([], session=session)
    monkeypatch.setattr(order_mod, "get_quick_order_amount", lambda: 500)
    quoted = []

    async def price(contract):
        return 100.0

    async def shortable(contract):
        return True

    async def quote(contract):
        quoted.append(contract.exchange)
        return {"symbol": "AAPL", "bid": 99.0, "ask": 100.0, "last": 99.5, "spread_pct": 0.01}

    monkeypatch.setattr(market_service, "get_contract_price", price)
    monkeypatch.setattr(market_service, "is_shortable", shortable)
    monkeypatch.setattr(market_service, "get_contract_quote", quote)

    result = asyncio.run(order_service.place_quick_order("AAPL", action))

    contract, order = ib.placed[0]
    assert order.orderType == "LMT" and order.outsideRth and order.lmtPrice == limit
    assert contract.exchange == exchange and quoted == ["SMART"]
    row = result["orders"][0]
    assert (row["orderType"], row["limitPrice"], row["exchange"]) == ("LIMIT", limit, exchange)


def test_quick_short_rejected_when_not_shortable(fake_ib, stub_contracts, monkeypatch):
    ib = fake_ib([])

    async def price(contract):
        return 100.0

    async def not_shortable(contract):
        return False

    monkeypatch.setattr(market_service, "get_contract_price", price)
    monkeypatch.setattr(market_service, "is_shortable", not_shortable)

    with pytest.raises(BadRequestError, match="not shortable"):
        asyncio.run(order_service.place_quick_order("AAPL", "SELL"))
    assert ib.placed == []


def test_close_fractional_position_closes_whole_shares(fake_ib):
    """IB rejects fractional API orders (error 10243): close the whole shares
    and report the fraction left open."""
    tza = Stock("TZA", "", "USD", conId=7)
    ib = fake_ib([_pos(tza, -18.8)])

    result = asyncio.run(position_service.close_position("TZA"))

    _, order = ib.placed[0]
    assert order.action == "BUY" and order.totalQuantity == 18
    assert result["quantity"] == 18 and result["fractionalRemainder"] == 0.8


def test_close_fraction_only_position_is_rejected_untouched(fake_ib):
    """A < 1 share position can't be closed via the API; its protective
    orders must be left in place rather than cancelled for nothing."""
    tza = Stock("TZA", "", "USD", conId=7)
    ib = fake_ib([_pos(tza, -0.8)])
    stop = FakeTrade(tza, SimpleNamespace(orderId=50, action="BUY", account=""))
    ib.resting.append(stop)

    with pytest.raises(BadRequestError, match="fractional"):
        asyncio.run(position_service.close_position("TZA"))
    assert ib.placed == [] and ib.cancelled == []


def test_whole_share_close_reports_no_remainder(fake_ib):
    ib = fake_ib([_pos(Stock("AAPL", "", "USD", conId=8), 10)])
    assert asyncio.run(position_service.close_position("AAPL"))["fractionalRemainder"] is None
    assert ib.placed[0][1].totalQuantity == 10


def test_executions_report_commission_from_stored_fill(monkeypatch):
    """IB answers reqExecutions with a fresh copy of each execution, without its
    commission report; ib_async 3 answers with the Fill it stored (live), which carries
    it. Driven through ib_async's real wrapper; only the socket is stubbed."""
    from ib_async import CommissionReport, Execution, Fill

    def fill(commission=None):
        ex = Execution(execId="E1", side="BOT", shares=1.0, price=12.5, orderId=7, clientId=1)
        cr = CommissionReport()
        if commission is not None:
            cr = CommissionReport(execId="E1", commissionAndFees=commission, realizedPNL=0.0)
        return Fill(Stock("F", "SMART", "USD"), ex, cr, None)

    from ib_async import IB

    ib = IB()
    ib.isConnected = ib.client.isConnected = lambda: True
    ib.wrapper.clientId = 1
    ids = iter(range(500, 600))
    ib.client.getReqId = lambda: next(ids)
    sent = []
    ib.client.reqExecutions = lambda req_id, _filter: sent.append(req_id)
    contract = Stock("F", "SMART", "USD", conId=9599491)
    ib.wrapper.execDetails(-1, contract, fill().execution)  # the live fill
    ib.wrapper.commissionReport(fill(commission=1.0).commissionReport)
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)

    async def run():
        asking = asyncio.ensure_future(order_service.get_executions())
        await asyncio.sleep(0)
        # IB answers with a fresh copy of the execution, without its commission report
        ib.wrapper.execDetails(sent[-1], contract, fill().execution)
        ib.wrapper.execDetailsEnd(sent[-1])
        return await asking

    [row] = asyncio.run(run())
    assert row["commission"] == 1.0 and row["realizedPNL"] == 0.0
    assert row["liquidity"] is None  # IB sent no flag (lastLiquidity 0)


def test_executions_say_whether_a_fill_added_or_removed_liquidity(monkeypatch):
    """IB's lastLiquidity (1 added, 2 removed, 3 routed out) decides a fill's Tiered cost:
    a rebate for adding, the venue fee for taking. It is saved with the day's fills."""
    from ib_async import CommissionReport, Execution, Fill

    def fill(eid, liq):
        ex = Execution(execId=eid, side="BOT", shares=1.0, price=12.5, orderId=7, lastLiquidity=liq)
        return Fill(Stock("F", "SMART", "USD"), ex, CommissionReport(), None)

    async def req_executions():
        return [fill("A", 1), fill("B", 2), fill("C", 3), fill("D", 9)]

    ib = SimpleNamespace(reqExecutionsAsync=req_executions, wrapper=SimpleNamespace(fills={}))
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    rows = asyncio.run(order_service.get_executions())
    assert [r["liquidity"] for r in rows] == ["add", "remove", "routed", None]


def _depth_book(monkeypatch, bids=0, asks=0, age=0.0):
    """get_depth over a fake book; returns the ticker for the test to fill."""
    from app.services.market import market_service as market_mod

    ticker = SimpleNamespace(
        domBids=[SimpleNamespace(price=100.0 - i, size=10.0) for i in range(bids)],
        domAsks=[SimpleNamespace(price=101.0 + i, size=10.0) for i in range(asks)],
    )

    @contextlib.asynccontextmanager
    async def use(contract, num_rows, smart):
        yield ticker

    async def stock(symbol):
        return SimpleNamespace(symbol=symbol)

    monkeypatch.setattr(
        market_mod,
        "market_depth",
        SimpleNamespace(
            ticker=use,
            age=lambda c: age,
            drop_idle=lambda c: None,
            note_reader=lambda c, r: None,
            book_age=lambda c: 0.5,
        ),
    )
    monkeypatch.setattr(market_mod.contracts, "stock", stock)
    return ticker


def _add_depth_rows(ticker, start, stop):
    for i in range(start, stop):
        ticker.domBids.append(SimpleNamespace(price=100.0 - i, size=10.0))
        ticker.domAsks.append(SimpleNamespace(price=101.0 + i, size=10.0))


def test_depth_snapshot_waits_out_the_gap_in_a_new_book(monkeypatch):
    """A new book lands in bursts with a pause between them: rows after the
    pause must not be missed."""
    from app.services.market import market_service as market_mod

    monkeypatch.setattr(market_mod, "DEPTH_FILL_SECONDS", 5.0)
    ticker = _depth_book(monkeypatch, bids=10, asks=10)

    async def run():
        async def second_burst():
            await asyncio.sleep(0.5)
            _add_depth_rows(ticker, 10, 20)

        burst = asyncio.create_task(second_burst())
        book = await market_mod.market_service.get_depth("QQQ", 20)
        await burst
        return book

    book = asyncio.run(run())
    assert len(book["bids"]) == 20 and len(book["asks"]) == 20


def test_depth_snapshot_returns_a_full_book_at_once(monkeypatch):
    from app.services.market import market_service as market_mod

    monkeypatch.setattr(market_mod, "DEPTH_FILL_SECONDS", 60.0)
    _depth_book(monkeypatch, bids=5, asks=5)
    book = asyncio.run(asyncio.wait_for(market_mod.market_service.get_depth("QQQ", 5), 1.0))
    assert len(book["bids"]) == 5 and len(book["asks"]) == 5


def test_depth_snapshot_polling_a_thin_book_stays_instant(monkeypatch):
    """Once a subscription has had time to fill, fewer rows than asked for is
    simply what the book has."""
    from app.services.market import market_service as market_mod

    monkeypatch.setattr(market_mod, "DEPTH_FILL_SECONDS", 60.0)
    _depth_book(monkeypatch, bids=3, asks=2, age=61.0)
    book = asyncio.run(asyncio.wait_for(market_mod.market_service.get_depth("QQQ", 20), 1.0))
    assert len(book["bids"]) == 3 and len(book["asks"]) == 2


def test_depth_snapshot_gives_up_on_filling_a_new_thin_book(monkeypatch):
    from app.services.market import market_service as market_mod

    monkeypatch.setattr(market_mod, "DEPTH_FILL_SECONDS", 0.05)
    _depth_book(monkeypatch, bids=3, asks=2)
    book = asyncio.run(asyncio.wait_for(market_mod.market_service.get_depth("QQQ", 20), 1.0))
    assert len(book["bids"]) == 3 and len(book["asks"]) == 2


def test_depth_snapshot_still_errors_on_an_empty_book(monkeypatch):
    from app.services.market import market_service as market_mod

    monkeypatch.setattr(market_mod, "SNAPSHOT_TIMEOUT", 0.05)
    _depth_book(monkeypatch)
    with pytest.raises(MarketDataError):
        asyncio.run(market_mod.market_service.get_depth("QQQ", 5))


def test_depth_pool_tracks_subscription_age():
    from app.core.ib.market_data import _DepthPool

    pool = _DepthPool()
    contract = SimpleNamespace(conId=1)
    ib = SimpleNamespace(reqMktDepth=lambda *a, **k: None, cancelMktDepth=lambda *a, **k: None)
    assert pool.age(contract) == math.inf, "unknown means long since filled"
    pool._subscribe(ib, contract, ("", 5, True))
    assert pool.age(contract) < 1.0
    pool._cancel(ib, contract, ("", 5, True))
    assert pool.age(contract) == math.inf


def test_depth_rejected_subscription_is_requested_again(monkeypatch):
    """IB rejects a depth request while all its lines are in use (error 309). The
    poll after a line frees up must ask again, not keep polling the dead one."""
    from app.core.ib import market_data as md
    from app.services.market import market_service as market_mod

    contract = SimpleNamespace(conId=1, symbol="AAA", exchange="SMART")
    requested = []

    class FakeIB:
        def isConnected(self):
            return True

        def reqMktDepth(self, contract, numRows, isSmartDepth):
            requested.append(contract.symbol)
            full = len(requested) > 1
            level = SimpleNamespace(price=10.0, size=100.0)
            return SimpleNamespace(domBids=[level] if full else [], domAsks=[level] if full else [])

        def cancelMktDepth(self, contract, isSmartDepth=False):
            pass

    ib = FakeIB()
    pool = md._DepthPool()
    monkeypatch.setattr(md, "ib_connection", SimpleNamespace(get_ib=lambda: ib, epoch=1))
    monkeypatch.setattr(market_mod, "market_depth", pool)
    monkeypatch.setattr(market_mod, "SNAPSHOT_TIMEOUT", 0.0)
    monkeypatch.setattr(market_mod, "DEPTH_FILL_SECONDS", 0.0)

    async def stock(symbol, exchange="SMART"):
        return contract

    monkeypatch.setattr(market_mod.contracts, "stock", stock)

    async def run():
        with pytest.raises(MarketDataError):
            await market_mod.market_service.get_depth("AAA")
        assert pool.active() == 0, "kept the rejected subscription"
        book = await market_mod.market_service.get_depth("AAA")
        assert book["bids"] and book["asks"] and requested == ["AAA", "AAA"]
        pool.drop_all()

    asyncio.run(run())


def test_open_orders_drop_other_clients_orders_gone_at_tws(monkeypatch):
    """IB sends status events only to the client that placed an order, so an
    MCP/TWS order cancelled there would stay 'Submitted' in our cache
    forever. Whatever reqAllOpenOrders no longer reports is retired."""
    stock = Stock("SPY", "SMART", "USD", conId=756733)

    def trade(order_id, client_id, perm_id, qty=1):
        order = SimpleNamespace(
            orderId=order_id, clientId=client_id, permId=perm_id, totalQuantity=qty
        )
        return FakeTrade(stock, order)

    ours, theirs_open, theirs_cancelled, theirs_filled = (
        trade(10, 1, 100),
        trade(35, 101, 200),
        trade(36, 101, 300),
        trade(37, 101, 400, qty=5),
    )

    class IB(FakeIB):
        client = SimpleNamespace(clientId=1)

        async def reqAllOpenOrdersAsync(self):
            return [theirs_open]  # ours hasn't been echoed yet; the others are gone

        def fills(self):
            return [SimpleNamespace(execution=SimpleNamespace(permId=400, shares=5.0))]

    ib = IB([])
    ib.resting = [ours, theirs_open, theirs_cancelled, theirs_filled]
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)

    asyncio.run(order_service.refresh_open_orders())

    assert ib.openTrades() == [ours, theirs_open]
    assert theirs_cancelled.orderStatus.status == "Cancelled"
    assert theirs_filled.orderStatus.status == "Filled"
    assert theirs_filled.orderStatus.filled == 5.0


def test_new_orders_are_refused_while_ib_servers_are_unreachable(
    fake_ib, stub_contracts, monkeypatch
):
    """11-24: TWS lost IB's servers for over an hour and an algo re-sent the same
    exit every minute; TWS could have released the copies on reconnect."""
    from app.core.errors import NotConnectedError

    ib = fake_ib([])
    monkeypatch.setattr(order_mod.ib_connection, "server_connected", False)

    async def run():
        for call in (
            order_service.place_market_order("AAPL", "BUY", 5),
            order_service.place_limit_order("AAPL", "SELL", 5, 150.0),
            order_service.place_stop_order("AAPL", "SELL", 5, 140.0),
            order_service.place_trailing_stop_order("AAPL", "SELL", 5, 2.0),
            order_service.place_bracket_order("AAPL", "BUY", 5, 150.0, 140.0),
            order_service.place_quick_order("AAPL", "BUY"),
        ):
            with pytest.raises(NotConnectedError, match="IBKR's servers"):
                await call

    asyncio.run(run())
    assert ib.placed == []
    monkeypatch.setattr(order_mod.ib_connection, "server_connected", True)
    asyncio.run(order_service.place_market_order("AAPL", "BUY", 5))
    assert len(ib.placed) == 1


def test_an_offline_cancel_is_still_sent(fake_ib, monkeypatch):
    """An order already sent has to stay cancellable (TWS passes the cancel on
    when its link returns)."""
    ib = fake_ib([])
    sent = []
    ib.reqGlobalCancel = lambda: sent.append("all")
    ib.openTrades = lambda: []
    monkeypatch.setattr(order_mod.ib_connection, "server_connected", False)
    asyncio.run(order_service.cancel_all_orders())
    assert sent == ["all"]


def test_stop_limit_order_maps_to_ib_stp_lmt(fake_ib, stub_contracts):
    """IB ignores outsideRth on a plain stop; a stop-limit is the one that
    works in extended hours (paper test 2026-11-25)."""
    ib = fake_ib([])

    result = asyncio.run(
        order_service.place_stop_order(
            "AAPL", "SELL", 5, 140.004, tif="GTC", outside_rth=True, limit_price=137.206
        )
    )

    (_, stp) = ib.placed[-1]
    assert stp.orderType == "STP LMT"
    assert float(stp.auxPrice) == 140.0 and float(stp.lmtPrice) == 137.21
    assert stp.outsideRth and stp.tif == "GTC"
    assert result["orderType"] == "STOP_LIMIT" and result["limitPrice"] == 137.21


def test_stop_limit_on_the_wrong_side_of_the_stop_is_refused():
    from conftest import api_request

    body = {
        "symbol": "AAPL",
        "action": "SELL",
        "quantity": 1,
        "stop_price": 140,
        "limit_price": 141,
    }
    assert api_request("POST", "/orders/stop", json=body).status_code == 422
    body |= {"action": "BUY", "limit_price": 139}
    assert api_request("POST", "/orders/stop", json=body).status_code == 422


def _client_ib(fake_ib, positions, client_id=1):
    """A FakeIB that knows its own client id, as the real session does."""
    ib = fake_ib(positions)
    ib.client = SimpleNamespace(clientId=client_id)

    async def all_open():  # TWS lists every resting order, any client's
        return list(ib.resting)

    ib.reqAllOpenOrdersAsync = all_open
    ib.fills = lambda: []
    return ib


def _order(order_id, client_id, action="SELL", perm_id=0):
    return SimpleNamespace(
        orderId=order_id, clientId=client_id, permId=perm_id, action=action, account=""
    )


def test_cancel_refuses_another_clients_order(fake_ib):
    """Paper 2026-11-26: the backend's cancel of an MCP client's order 101855
    answered 'cancelled' while IB replied 10147 and the order kept working.
    Another client's order is a 400 naming who placed it; nothing is sent."""
    ko = Stock("KO", "SMART", "USD", conId=8894)
    ib = _client_ib(fake_ib, [])
    ib.resting = [FakeTrade(ko, _order(101855, 150, "BUY", 449333729))]

    with pytest.raises(BadRequestError, match="API client 150"):
        asyncio.run(order_service.cancel_order(101855))
    assert ib.cancelled == []

    ib.resting = [FakeTrade(ko, _order(7, 0, "BUY"))]
    with pytest.raises(BadRequestError, match="placed by TWS"):
        asyncio.run(order_service.cancel_order(7))
    assert ib.cancelled == []


def test_cancel_with_a_shared_id_cancels_only_our_own_order(fake_ib):
    """Ids are per client: the same number can be ours and an MCP server's.
    IB would cancel ours, so that's the one we cancel and report."""
    ko = Stock("KO", "SMART", "USD", conId=8894)
    ib = _client_ib(fake_ib, [])
    theirs, ours = FakeTrade(ko, _order(42, 101)), FakeTrade(ko, _order(42, 1))
    ib.resting = [theirs, ours]

    assert asyncio.run(order_service.cancel_order(42))["cancelled"] is True
    assert ours.orderStatus.status == "Cancelled"
    assert theirs.orderStatus.status == "Submitted"


def test_close_refuses_while_another_clients_exit_order_works(fake_ib):
    """Our cancel can't remove a stop placed in TWS or by an MCP server, so
    closing anyway would leave it working: when it triggered it would open
    a fresh short. The close is refused before anything is cancelled."""
    aapl = Stock("AAPL", "", "USD", conId=8)
    ib = _client_ib(fake_ib, [_pos(aapl, 10)])
    ours, theirs = FakeTrade(aapl, _order(5, 1)), FakeTrade(aapl, _order(9, 0))
    ib.resting = [ours, theirs]

    with pytest.raises(BadRequestError, match=r"AAPL: not closed.*TWS"):
        asyncio.run(position_service.close_position("AAPL"))
    assert ib.placed == [] and ib.cancelled == []

    ib.resting = [ours]  # cancelled in TWS: now it closes, cancelling our own stop first
    result = asyncio.run(position_service.close_position("AAPL"))
    assert ib.cancelled == [5] and ib.placed[0][1].totalQuantity == 10
    assert result["cancelledOrders"] == [5]


def test_close_does_not_cancel_again_a_stop_already_being_cancelled(fake_ib, monkeypatch):
    """Paper 2026-12-02: gap continuation cancelled its stop, then asked for the close; the
    close cancelled the same stop again and IB answered error 10148 (state PendingCancel).
    A stop whose cancel is already on its way is waited for, not cancelled twice."""
    aapl = Stock("AAPL", "", "USD", conId=8)
    ib = _client_ib(fake_ib, [_pos(aapl, 10)])
    stop = FakeTrade(aapl, _order(5, 1), status="PendingCancel")
    ib.resting = [stop]
    monkeypatch.setattr(position_mod, "CANCEL_CONFIRM_TIMEOUT", 0.3)

    async def run():
        async def confirm():  # IB confirms the algo's own cancel
            await asyncio.sleep(0.05)
            stop.orderStatus.status = "Cancelled"

        task = asyncio.create_task(confirm())
        result = await position_service.close_position("AAPL")
        await task
        return result

    result = asyncio.run(run())
    assert ib.cancelled == []
    assert result["cancelledOrders"] == [5] and ib.placed[0][1].totalQuantity == 10


def test_close_all_reports_the_refused_symbol_and_closes_the_rest(fake_ib):
    aapl, msft = Stock("AAPL", "", "USD", conId=8), Stock("MSFT", "", "USD", conId=9)
    ib = _client_ib(fake_ib, [_pos(aapl, 10), _pos(msft, 3)])
    ib.resting = [FakeTrade(aapl, _order(9, 150))]

    results = asyncio.run(position_service.close_all_positions())

    by = {r["symbol"]: r for r in results}
    assert by["AAPL"]["status"] == "Error" and "API client 150" in by["AAPL"]["error"]
    assert [c.symbol for c, _ in ib.placed] == ["MSFT"]


def test_on_close_orders_are_moc_or_loc_and_may_join_the_stops_oca_group(fake_ib, stub_contracts):
    """The closing auction pays no spread (gap_continuation's 15:55 closes paid +22.5 bp vs their
    arrival quote on 12-01..07); joined to the protective stop's OCA group, the first of the two
    to fill cancels the other, so the position is never sold twice nor left unprotected."""
    from app.core.orders.order_tags import ORDER_REF

    ib = fake_ib([])
    token = ORDER_REF.set("algo:gap_continuation")
    try:
        moc = asyncio.run(order_service.place_on_close_order("AAPL", "SELL", 7))
        loc = asyncio.run(
            order_service.place_on_close_order(
                "AAPL", "BUY", 3, limit_price=150.004, oca_group="stop-g", oca_type=2
            )
        )
    finally:
        ORDER_REF.reset(token)
    (_, m), (_, lo) = ib.placed[-2:]
    assert (m.orderType, m.action, float(m.totalQuantity), m.tif) == ("MOC", "SELL", 7.0, "DAY")
    assert m.orderRef == "algo:gap_continuation" and not m.ocaGroup
    assert (lo.orderType, float(lo.lmtPrice), lo.ocaGroup, lo.ocaType) == (
        "LOC",
        150.0,
        "stop-g",
        2,
    )
    assert moc["orderType"] == "MARKET_ON_CLOSE" and "limitPrice" not in moc
    assert loc["orderType"] == "LIMIT_ON_CLOSE" and loc["limitPrice"] == 150.0


def test_an_on_close_order_joins_its_oca_group_without_block_by_default(fake_ib, stub_contracts):
    """12-14: IB refused all 5 of gap's MOCs, joined to their stops' OCA groups as type 1: "Rejected
    by System: Invalid OCA handling method". An on-close order in a group defaults to type 3."""
    ib = fake_ib([])
    asyncio.run(order_service.place_on_close_order("AAPL", "SELL", 7, oca_group="stop-g"))
    (_, m) = ib.placed[-1]
    assert (m.orderType, m.ocaGroup, m.ocaType) == ("MOC", "stop-g", 3)


def test_the_on_close_route_validates_and_passes_the_request(monkeypatch):
    from conftest import api_request

    seen = []

    async def place(symbol, action, quantity, limit_price=None, oca_group=None, oca_type=None):
        seen.append((symbol, action, quantity, limit_price, oca_group, oca_type))
        return {"orderId": 1}

    monkeypatch.setattr(order_service, "place_on_close_order", place)
    body = {"symbol": "aapl", "action": "sell", "quantity": 5}
    assert api_request("POST", "/orders/on-close", json=body).status_code == 200
    body |= {"limit_price": 151.5, "oca_group": "g", "oca_type": 1}
    assert api_request("POST", "/orders/on-close", json=body).status_code == 200
    assert seen == [("AAPL", "SELL", 5, None, None, None), ("AAPL", "SELL", 5, 151.5, "g", 1)]
    for bad in ({"quantity": 0}, {"limit_price": -1}, {"oca_type": 4}, {"action": "HOLD"}):
        assert api_request("POST", "/orders/on-close", json=body | bad).status_code == 422, bad
