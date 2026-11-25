"""Robustness: shared market-data subscriptions, the shortable check,
closing positions with resting exit orders, request timeouts, bracket orders,
and the error envelope for validation / unknown routes."""

import asyncio
import math
from types import SimpleNamespace

import pytest
from ib_async import Stock

from app.core import ib_connection as conn_mod
from app.core.errors import NotConnectedError, UpstreamTimeoutError
from app.core.ib_connection import ib_connection, ib_request
from app.core.market_data import market_data
from app.services import position_service as position_mod
from app.services.market_service import market_service
from app.services.order_service import order_service
from app.services.position_service import position_service
from conftest import api_request
from tests.test_services import FakeIB, FakeTrade, _pos

# --- shared market-data subscriptions ---


class FakeTicker:
    def __init__(self):
        self.bid = self.ask = self.last = self.close = math.nan
        self.bidSize = self.askSize = self.lastSize = math.nan
        self.shortableShares = math.nan

    def marketPrice(self):
        if self.bid == self.bid and self.ask == self.ask:
            return (self.bid + self.ask) / 2
        return self.last


class FakeMktIB:
    """ib_async-like: one Ticker per conId that survives cancel (stale values)."""

    def __init__(self, on_subscribe=None):
        self.tickers = {}
        self.subscribed = []
        self.cancelled = []
        self.on_subscribe = on_subscribe

    def isConnected(self):
        return True

    def reqMktData(self, contract, ticks, snapshot, regulatory):
        ticker = self.tickers.setdefault(contract.conId, FakeTicker())
        self.subscribed.append((contract.conId, ticks))
        if self.on_subscribe:
            asyncio.get_running_loop().call_later(0.05, self.on_subscribe, ticker)
        return ticker

    def cancelMktData(self, contract):
        self.cancelled.append(contract.conId)


@pytest.fixture
def mkt_ib(monkeypatch):
    def install(**kwargs):
        ib = FakeMktIB(**kwargs)
        monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
        monkeypatch.setattr(market_data, "linger", 0.05)
        return ib

    return install


def _fill_book(ticker):
    ticker.bid, ticker.ask, ticker.last = 99.0, 101.0, 100.0


SPY = Stock("SPY", "SMART", "USD", conId=756733)


def _stale_close(ticker):
    ticker.close = 374.41  # IB's close tick: a session older than the last trade


@pytest.mark.parametrize("bar", [345.82, None])
def test_closed_market_price_prefers_latest_bar_to_close_tick(mkt_ib, monkeypatch, bar):
    """Between sessions a ticker can carry only IB's close tick, which may be
    a session stale: price and quote use the latest 1-min bar, and the close
    only when there are no bars."""
    mkt_ib(on_subscribe=_stale_close)
    monkeypatch.setattr(market_service, "_last_close", {})

    async def last_bar(contract):
        return bar

    monkeypatch.setattr(market_service, "_last_bar_close", last_bar)

    async def run():
        price = await market_service.get_contract_price_or_last(SPY)
        quote = await market_service.get_contract_quote(SPY)
        return price, quote

    price, quote = asyncio.run(run())
    want = bar if bar is not None else 374.41
    assert price == want
    assert quote["last"] == want and quote["data_type"] == "none" and not quote["live"]


def test_concurrent_requests_share_one_subscription(mkt_ib):
    """Overlapping quote + price on one symbol must not each subscribe (ib_async
    would clobber the first reqId and leak a market-data line)."""
    ib = mkt_ib(on_subscribe=_fill_book)

    async def run():
        quote, price = await asyncio.gather(
            market_service.get_contract_quote(SPY), market_service.get_contract_price(SPY)
        )
        assert ib.cancelled == [], "cancelled while lingering"
        await asyncio.sleep(0.15)
        return quote, price

    quote, price = asyncio.run(run())
    assert ib.subscribed == [(756733, "236")]
    assert ib.cancelled == [756733], "subscription must be released after the linger"
    assert quote["bid"] == 99.0 and quote["ask"] == 101.0 and price == 100.0


def test_resubscribe_does_not_return_stale_quote(mkt_ib):
    """A re-requested ticker still holds the old bid/ask; those must be cleared
    so the quote waits for (here: never-arriving) fresh data."""
    ib = mkt_ib()
    ib.tickers[SPY.conId] = FakeTicker()
    _fill_book(ib.tickers[SPY.conId])  # left over from an earlier subscription

    async def no_history(contract):
        return None

    async def run():
        market_service._last_bar_close = no_history
        try:
            return await market_service.get_contract_quote(SPY)
        finally:
            del market_service._last_bar_close

    quote = asyncio.run(run())
    assert quote["bid"] is None and quote["ask"] is None and quote["last"] is None


def test_new_session_forgets_old_subscriptions(mkt_ib, monkeypatch):
    ib1 = mkt_ib(on_subscribe=_fill_book)

    async def first():
        await market_service.get_contract_quote(SPY)

    asyncio.run(first())

    ib2 = FakeMktIB(on_subscribe=_fill_book)
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib2)
    asyncio.run(first())
    assert len(ib1.subscribed) == 1 and len(ib2.subscribed) == 1


@pytest.mark.parametrize(
    "shares, expected",
    [
        (math.nan, True),  # unknown -> allow
        (0.0, False),  # explicitly none available
        (5_000_000.0, True),
    ],
)
def test_is_shortable_reads_tick_236(mkt_ib, shares, expected):
    def publish(ticker):
        ticker.shortableShares = shares

    mkt_ib(on_subscribe=publish)
    assert asyncio.run(market_service.is_shortable(SPY)) is expected


# --- closing with resting exit orders ---


@pytest.fixture
def close_ib(monkeypatch):
    def install(positions):
        ib = FakeIB(positions)
        monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
        monkeypatch.setattr(position_mod, "_current_session", lambda: "RTH")
        monkeypatch.setattr(position_mod, "CANCEL_CONFIRM_TIMEOUT", 0.5)
        return ib

    return install


def _resting(contract, action, order_id, account="DU1"):
    order = SimpleNamespace(orderId=order_id, action=action, account=account)
    return FakeTrade(contract, order)


def test_close_cancels_protective_stop_first(close_ib):
    """A SELL stop left behind on a closed long would later open a short."""
    aapl = Stock("AAPL", "", "USD", conId=265598)
    other = Stock("MSFT", "", "USD", conId=272093)
    ib = close_ib([_pos(aapl, 10)])
    ib.resting = [
        _resting(aapl, "SELL", 50),  # protective stop -> cancel
        _resting(aapl, "BUY", 51),  # same symbol, adds to the long -> leave
        _resting(other, "SELL", 52),  # other symbol -> leave
    ]

    result = asyncio.run(position_service.close_position("AAPL"))

    assert ib.cancelled == [50]
    assert result["cancelledOrders"] == [50]
    _, order = ib.placed[0]
    assert order.action == "SELL" and order.totalQuantity == 10


def test_close_is_noop_when_stop_filled_during_cancel(close_ib):
    """If the stop fills while being cancelled, the position is already flat;
    placing the close anyway would open a short."""
    aapl = Stock("AAPL", "", "USD", conId=265598)
    position = _pos(aapl, 10)
    ib = close_ib([position])
    ib.resting = [_resting(aapl, "SELL", 50)]

    def stop_fills(trade):
        trade.orderStatus.status = "Filled"
        ib._positions = []

    ib.on_cancel = stop_fills

    result = asyncio.run(position_service.close_position("AAPL"))

    assert result["status"] == "AlreadyFlat"
    assert ib.placed == []


def _stuck_close(ib, contract, order_type="MKT", client_id=1, at_tws=True):
    """An earlier exit whose cancel TWS never confirms (2026-11-24)."""
    ib.client = SimpleNamespace(clientId=1)
    trade = _resting(contract, "SELL", 60)
    trade.order.orderType, trade.order.clientId = order_type, client_id
    trade.order.permId, trade.order.totalQuantity = 600, 10
    ib.resting = [trade]
    ib.cancelOrder = lambda order: ib.cancelled.append(order.orderId)

    async def open_orders():
        return [trade] if at_tws else []

    ib.reqAllOpenOrdersAsync = open_orders
    return trade


def test_a_close_never_joins_an_earlier_close_that_may_still_fill(close_ib):
    """Both would fill: 20 shares sold from a 10-share long."""
    aapl = Stock("AAPL", "", "USD", conId=265598)
    ib = close_ib([_pos(aapl, 10)])
    trade = _stuck_close(ib, aapl)
    for _ in range(2):  # an algo retries every tick
        with pytest.raises(UpstreamTimeoutError, match="60"):
            asyncio.run(position_service.close_position("AAPL"))
    assert ib.placed == [] and ib.cancelled == [60, 60]
    assert asyncio.run(position_service.close_all_positions())[0]["status"] == "Error"
    trade.orderStatus.status = "Cancelled"  # confirmed at last
    asyncio.run(position_service.close_position("AAPL"))
    assert [o.totalQuantity for _, o in ib.placed] == [10]


def test_a_refused_close_keeps_the_protective_stop(close_ib):
    """The stop is cancelled only once nothing else can block the close."""
    aapl = Stock("AAPL", "", "USD", conId=265598)
    ib = close_ib([_pos(aapl, 10)])
    target = _stuck_close(ib, aapl, "LMT")
    stop = _resting(aapl, "SELL", 50)
    stop.order.orderType, stop.order.clientId = "STP", 1
    ib.resting.insert(0, stop)
    with pytest.raises(UpstreamTimeoutError, match="60"):
        asyncio.run(position_service.close_position("AAPL"))
    assert ib.cancelled == [60] and ib.placed == []

    target.orderStatus.status = "Cancelled"
    result = asyncio.run(position_service.close_position("AAPL"))
    assert ib.cancelled == [60, 50] and result["cancelledOrders"] == [50]
    assert [o.totalQuantity for _, o in ib.placed] == [10]


def test_a_failed_order_list_counts_as_still_working(close_ib):
    aapl = Stock("AAPL", "", "USD", conId=265598)
    ib = close_ib([_pos(aapl, 10)])
    _stuck_close(ib, aapl)

    async def down():
        raise ConnectionError("Not connected")

    ib.reqAllOpenOrdersAsync = down
    with pytest.raises(UpstreamTimeoutError):
        asyncio.run(position_service.close_position("AAPL"))
    assert ib.placed == []


@pytest.mark.parametrize(
    "stuck",
    [
        {"at_tws": False},  # only in our cache: TWS no longer has it
        {"order_type": "STP"},  # a stop away from the market: getting flat matters more
        {"order_type": "TRAIL"},
        {"client_id": 101},  # another client's order: we can never confirm its cancel
    ],
    ids=["gone at TWS", "stop", "trail", "other client"],
)
def test_other_unconfirmed_cancels_do_not_block_a_close(close_ib, stuck):
    aapl = Stock("AAPL", "", "USD", conId=265598)
    ib = close_ib([_pos(aapl, 10)])
    _stuck_close(ib, aapl, **stuck)
    asyncio.run(position_service.close_position("AAPL"))
    assert [o.totalQuantity for _, o in ib.placed] == [10]


# --- request timeouts / error envelope ---


def test_ib_request_timeout_raises_504_error():
    async def never():
        await asyncio.sleep(10)

    with pytest.raises(UpstreamTimeoutError, match="contract lookup"):
        asyncio.run(ib_request(never(), "contract lookup", timeout=0.05))
    assert UpstreamTimeoutError.status_code == 504


def test_ib_socket_error_maps_to_503(monkeypatch):
    async def dropped():
        raise ConnectionError("Not connected")

    monkeypatch.setattr(order_service, "get_open_orders", dropped)
    response = api_request("GET", "/orders/open")
    assert response.status_code == 503 and response.json()["success"] is False


def test_validation_error_detail_is_a_string():
    """The frontend renders ``detail`` as text; FastAPI's default is a list."""
    response = api_request(
        "POST", "/orders/market", json={"symbol": "AAPL", "action": "BUY", "quantity": 0}
    )
    body = response.json()
    assert response.status_code == 422 and body["success"] is False
    assert isinstance(body["detail"], str) and "quantity" in body["detail"]
    assert body["errors"]


def test_unknown_route_uses_envelope():
    response = api_request("GET", "/nope")
    assert response.status_code == 404
    assert response.json() == {"success": False, "detail": "Not Found"}


def test_query_bounds_are_enforced():
    assert api_request("GET", "/market/depth/SPY?num_rows=500").status_code == 422
    assert api_request("GET", "/watchlist/top-trade-rate?limit=0").status_code == 422


def test_server_connectivity_tracking():
    conn = conn_mod.IBConnection()
    conn.server_connected = True
    epoch = conn.epoch
    conn._on_error(-1, 1100, "Connectivity lost", None)
    assert conn.server_connected is False
    conn._on_error(-1, 1101, "Restored, data lost", None)
    assert conn.server_connected is True and conn.epoch == epoch + 1


# --- bracket orders ---


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "BUY", "limit_price": 100, "take_profit_price": 99, "stop_loss_price": 95},
        {"action": "SELL", "limit_price": 100, "take_profit_price": 105, "stop_loss_price": 110},
    ],
)
def test_bracket_rejects_misordered_prices(payload):
    response = api_request(
        "POST", "/orders/bracket", json={"symbol": "AAPL", "quantity": 1, **payload}
    )
    assert response.status_code == 422 and "bracket" in response.json()["detail"]


class BracketIB:
    def __init__(self):
        self.placed = []
        self._next_id = 0
        self.client = SimpleNamespace(getReqId=self._req_id)

    def _req_id(self):
        self._next_id += 1
        return self._next_id

    def placeOrder(self, contract, order):
        self.placed.append(order)
        return FakeTrade(contract, order)


@pytest.fixture
def bracket_ib(monkeypatch):
    async def contract(symbol, exchange="SMART"):
        return Stock(symbol, exchange, "USD", conId=1)

    from app.core.contracts import contracts

    ib = BracketIB()
    monkeypatch.setattr(contracts, "stock", contract)
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    return ib


def test_bracket_places_parent_and_children(bracket_ib):
    response = api_request(
        "POST",
        "/orders/bracket",
        json={
            "symbol": "aapl",
            "action": "buy",
            "quantity": 10,
            "limit_price": 100.004,
            "take_profit_price": 104,
            "stop_loss_price": 98,
            "tif": "gtc",
        },
    )
    body = response.json()
    assert response.status_code == 200, body
    parent, tp, stop = bracket_ib.placed
    assert (parent.orderType, parent.action, parent.lmtPrice) == ("LMT", "BUY", 100.0)
    assert (tp.orderType, tp.action, tp.parentId) == ("LMT", "SELL", parent.orderId)
    assert (stop.orderType, stop.action, stop.parentId) == ("STP", "SELL", parent.orderId)
    # Only the last leg transmits, so the stop can never be dropped.
    assert [o.transmit for o in bracket_ib.placed] == [False, False, True]
    assert all(o.tif == "GTC" for o in bracket_ib.placed)
    assert body["data"]["stopLoss"]["orderId"] == stop.orderId


def test_entry_with_attached_stop_only(bracket_ib):
    response = api_request(
        "POST",
        "/orders/bracket",
        json={
            "symbol": "AAPL",
            "action": "BUY",
            "quantity": 5,
            "limit_price": 50,
            "stop_loss_price": 49.5,
        },
    )
    body = response.json()
    assert response.status_code == 200, body
    parent, stop = bracket_ib.placed
    assert stop.parentId == parent.orderId and stop.auxPrice == 49.5
    assert [o.transmit for o in bracket_ib.placed] == [False, True]
    assert body["data"]["takeProfit"] is None


def test_bracket_exit_oca_and_adjustable_trailing_stop(bracket_ib):
    """Broker-managed exits: with oca_type the exit legs share an explicit OCA
    group (2 = reduce the others on fill) that later orders can join, and the
    stop is an IB adjustable stop that becomes a $-trailing stop at the
    trigger. Attached legs keep the parent's quantity (TWS enforces it)."""
    response = api_request(
        "POST",
        "/orders/bracket",
        json={
            "symbol": "AAPL",
            "action": "BUY",
            "quantity": 10,
            "limit_price": 100,
            "stop_loss_price": 98,
            "oca_type": 2,
            "stop_adjust_trigger_price": 101,
            "stop_adjust_stop_price": 100,
            "stop_adjust_trailing_amount": 1.32,
        },
    )
    assert response.status_code == 200, response.json()
    parent, stop = bracket_ib.placed
    assert stop.totalQuantity == 10
    assert (stop.ocaGroup, stop.ocaType) == (f"bracket-{parent.orderId}", 2)
    assert (stop.triggerPrice, stop.adjustedStopPrice) == (101, 100)
    assert (stop.adjustedOrderType, stop.adjustedTrailingAmount) == ("TRAIL", 1.32)
    assert stop.adjustableTrailingUnit == 0


def test_bracket_without_oca_type_keeps_default_oca(bracket_ib):
    api_request(
        "POST",
        "/orders/bracket",
        json={
            "symbol": "AAPL",
            "action": "BUY",
            "quantity": 4,
            "limit_price": 100,
            "stop_loss_price": 98,
            "take_profit_price": 103,
        },
    )
    _, tp, stop = bracket_ib.placed
    assert tp.ocaGroup == stop.ocaGroup == "" and stop.adjustedOrderType == ""
    assert tp.totalQuantity == stop.totalQuantity == 4


@pytest.mark.parametrize(
    "extra, message",
    [
        ({"stop_adjust_trigger_price": 101}, "go together"),
        ({"stop_adjust_trailing_amount": 1}, "needs a stop adjustment"),
        # trigger on the loss side / adjusted stop looser than the original
        ({"stop_adjust_trigger_price": 99, "stop_adjust_stop_price": 98.5}, "stop adjustment"),
        ({"stop_adjust_trigger_price": 101, "stop_adjust_stop_price": 97}, "stop adjustment"),
        ({"oca_type": 4}, "oca_type"),
    ],
)
def test_bracket_rejects_bad_exit_management(extra, message):
    response = api_request(
        "POST",
        "/orders/bracket",
        json={
            "symbol": "AAPL",
            "action": "BUY",
            "quantity": 10,
            "limit_price": 100,
            "stop_loss_price": 98,
            **extra,
        },
    )
    assert response.status_code == 422 and message in response.json()["detail"]


def test_limit_order_can_join_an_oca_group(bracket_ib):
    """A partial take-profit placed after the fill joins the stop's group."""
    response = api_request(
        "POST",
        "/orders/limit",
        json={
            "symbol": "AAPL",
            "action": "SELL",
            "quantity": 5,
            "limit_price": 101,
            "oca_group": "25660689",
            "oca_type": 2,
        },
    )
    assert response.status_code == 200, response.json()
    (order,) = bracket_ib.placed
    assert (order.ocaGroup, order.ocaType, order.totalQuantity) == ("25660689", 2, 5)


def test_tws_order_fields_sync_into_our_trades():
    """TWS renames a bracket's OCA group (and owns trail/adjustment state);
    ib_async doesn't copy those back, so the connection's hook must."""
    from ib_async import IB, LimitOrder, OrderState, Trade
    from ib_async.order import OrderStatus as Status

    from app.core.ib_connection import sync_tws_order_fields

    ib = IB()
    sync_tws_order_fields(ib)
    ours = LimitOrder("SELL", 2, 195, orderId=7, clientId=1, ocaGroup="bracket-6", ocaType=2)
    ib.wrapper.trades[ib.wrapper.orderKey(1, 7, 0)] = Trade(Stock("AAPL"), ours, Status(7), [], [])
    echo = LimitOrder("SELL", 2, 195, orderId=7, clientId=1, ocaGroup="25660689", ocaType=2)
    echo.adjustedOrderType, echo.triggerPrice = "TRAIL", 202
    ib.wrapper.openOrder(7, Stock("AAPL"), echo, OrderState(status="PreSubmitted"))
    assert ours.ocaGroup == "25660689" and ours.ocaType == 2
    assert (ours.adjustedOrderType, ours.triggerPrice) == ("TRAIL", 202)


@pytest.mark.parametrize(
    "price, mode, expected",
    [
        (101.326, "nearest", 101.33),
        (100 * 1.005, "up", 100.5),  # float noise must not bump a tick
        (199.999, "down", 199.99),
        (0.123456, "nearest", 0.1235),  # sub-dollar: $0.0001 increments
        (0.99996, "nearest", 1.0),
    ],
)
def test_round_to_tick(price, mode, expected):
    from app.core.ticks import round_to_tick

    assert round_to_tick(price, mode) == expected


def test_orders_snap_to_valid_ticks(monkeypatch):
    ib = FakeIB([])
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)

    async def contract(symbol, exchange="SMART"):
        return Stock(symbol, exchange, "USD", conId=1)

    from app.core.contracts import contracts

    monkeypatch.setattr(contracts, "stock", contract)

    async def run():
        await order_service.place_limit_order("PENNY", "BUY", 100, 0.512345)
        await order_service.place_stop_order("AAPL", "SELL", 1, 150.123)

    asyncio.run(run())
    (_, lmt), (_, stp) = ib.placed
    assert lmt.lmtPrice == 0.5123 and stp.auxPrice == 150.12


def test_line_budget_releases_idle_lines_then_refuses(mkt_ib, monkeypatch):
    """IBKR allows 100 simultaneous lines per account: at the budget the
    longest-idle lingering line is cancelled to make room, and when every line
    is in use the request fails (503) instead of asking IB for one more."""
    from app.core import market_data as md
    from app.core.errors import MarketDataError

    ib = mkt_ib()
    budget = md._LineBudget(2)
    stocks, options = md._MktDataPool(budget), md._OptionDataPool(budget)
    stocks.linger = options.linger = 60.0  # lines stay idle-but-held
    monkeypatch.setattr(md, "LINE_WAIT", 0.1)

    def c(con_id):
        return SimpleNamespace(conId=con_id, symbol=f"S{con_id}", exchange="SMART")

    async def run():
        async with stocks.ticker(c(1)):
            pass
        async with options.ticker(c(2)):
            pass
        assert budget.used() == 2
        async with stocks.ticker(c(3)):  # full: the oldest idle line (1) goes
            assert ib.cancelled == [1] and budget.used() == 2
            async with options.ticker(c(2)):  # an existing line needs no room
                pass
            async with options.ticker(c(4)):  # 2 is idle again: it goes
                assert ib.cancelled == [1, 2]
                with pytest.raises(MarketDataError):  # 3 and 4 both in use
                    async with stocks.ticker(c(5)):
                        pass
        assert 5 not in [con for con, _ in ib.subscribed]

    asyncio.run(run())


def test_a_fourth_book_takes_an_abandoned_line_never_one_being_polled(monkeypatch):
    """11-24: top trade rate, the Book Recorder and order flow held all 3 depth
    lines. Each time one of them moved to a new symbol its old book lingered 10 s,
    so IB rejected the new one (error 309) for 7-10 s. Between polls the books
    still in use are idle too and must not be the ones given up."""
    from app.core import market_data as md
    from app.core.errors import MarketDataError

    log: list[tuple[str, int]] = []

    class IB:
        def isConnected(self):
            return True

        def reqMktDepth(self, contract, numRows, isSmartDepth):
            log.append(("sub", contract.conId))
            return SimpleNamespace(domBids=[], domAsks=[])

        def cancelMktDepth(self, contract, isSmartDepth=False):
            log.append(("cancel", contract.conId))

    ib = IB()
    monkeypatch.setattr(md, "ib_connection", SimpleNamespace(get_ib=lambda: ib, epoch=1))
    monkeypatch.setattr(md, "LINE_WAIT", 1.0)
    pool = md._DepthPool(md._LineBudget(3, 0.2, md.DEPTH_FULL))

    def c(con_id):
        return SimpleNamespace(conId=con_id, symbol=f"S{con_id}", exchange="SMART")

    async def read(con_id):
        async with pool.ticker(c(con_id), 5, True):
            pass

    async def poll(con_id, stop):
        while not stop.is_set():
            await read(con_id)
            await asyncio.sleep(0.05)

    async def run():
        await read(3)  # the abandoned book: its reader moved on
        stop = asyncio.Event()
        pollers = [asyncio.create_task(poll(i, stop)) for i in (1, 2)]
        await asyncio.sleep(0.02)
        await read(4)  # waits until 3 has been unread for min_idle
        assert ("cancel", 3) in log and pool.active() == 3
        assert log.index(("cancel", 3)) < log.index(("sub", 4))
        pollers.append(asyncio.create_task(poll(4, stop)))
        await asyncio.sleep(0.02)
        with pytest.raises(MarketDataError, match="3 market-depth lines"):  # all three in use
            await read(5)
        stop.set()
        await asyncio.gather(*pollers)
        assert [e for e in log if e[0] == "cancel"] == [("cancel", 3)]
        assert ("sub", 5) not in log, "asked IB for a 4th book"
        pool.drop_all()

    asyncio.run(run())


def test_the_depth_pool_is_capped_at_ibs_limit():
    from app.core import market_data as md

    assert md.market_depth._budget is md.depth_lines
    assert md.depth_lines.limit == 3 and md.market_depth not in md.lines.pools
    assert 2.0 < md.DEPTH_MIN_IDLE < md.LINE_WAIT  # above a 2 s poll, reachable in the wait


def test_offline_close_is_refused_and_keeps_the_protective_stop(close_ib, monkeypatch):
    """While TWS has no link to IB's servers the close can't reach the market:
    cancelling the stop for it would leave the position naked."""
    aapl = Stock("AAPL", "", "USD", conId=265598)
    ib = close_ib([_pos(aapl, 10)])
    ib.resting = [_resting(aapl, "SELL", 50)]
    monkeypatch.setattr(ib_connection, "server_connected", False)
    with pytest.raises(NotConnectedError, match="IBKR's servers"):
        asyncio.run(position_service.close_position("AAPL"))
    with pytest.raises(NotConnectedError):
        asyncio.run(position_service.close_all_positions())
    assert ib.cancelled == [] and ib.placed == []


def test_a_refused_line_lowers_the_budget_and_frees_the_request(mkt_ib, monkeypatch):
    """11-24: TWS said 101 instruments were asked for with a limit of 100: the
    backend (70), several MCP servers (25 each) and TWS's own windows could add
    up to more. A refusal must stop this process asking for more, and must not
    leave a request that never fills holding a line for 30 s."""
    from app.core import market_data as md

    mkt_ib()
    budget = md._LineBudget(50)
    pool = md._MktDataPool(budget)
    pool.linger = 60.0
    monkeypatch.setattr(md, "MIN_LINES", 3)

    def c(con_id):
        return SimpleNamespace(conId=con_id, symbol=f"S{con_id}", exchange="SMART")

    async def run():
        for i in range(1, 13):
            async with pool.ticker(c(i)):
                pass
        assert budget.used() == 12 and budget.limit == 50
        async with pool.ticker(c(99)):
            budget.refused(c(99))  # IB: no line for it
            assert budget.limit == 12 - md.LINES_SPARE
        assert pool._subs.get(99) is None, "kept the refused request"
        assert budget.used() == 12
        async with pool.ticker(c(99)):  # asked again, within the lower limit
            assert budget.used() <= 7
        budget.refused(c(99))  # a second refusal only lowers it further
        assert budget.limit <= 7
        budget._cap_until = 0.0  # 15 minutes later
        assert budget.limit == 50

    asyncio.run(run())


def test_error_101_reaches_the_line_budget(monkeypatch):
    seen = []
    monkeypatch.setattr(ib_connection, "lines_full_callbacks", [seen.append])
    contract = SimpleNamespace(symbol="AIOT", conId=385818294)
    ib_connection._on_error(83304, 101, "Max number of tickers has been reached", contract)
    ib_connection._on_error(1, 200, "No security definition", contract)
    assert seen == [contract]


def test_every_share_of_the_lines_fits_the_account_limit():
    """Backend + 4 MCP servers stay under IBKR's 100 with room for TWS."""
    import re
    from pathlib import Path

    from app.core import market_data as md

    mcp = Path(__file__).parents[1] / "mcp_server.py"
    share = int(re.search(r'IB_MAX_MKT_LINES", "(\d+)"', mcp.read_text()).group(1))
    assert md.MAX_LINES + 4 * share <= 90
