"""Robustness: shared market-data subscriptions, the shortable check,
closing positions with resting exit orders, request timeouts, bracket orders,
and the error envelope for validation / unknown routes."""

import asyncio
import math
from decimal import Decimal
from types import SimpleNamespace

import pytest
from ib_async import Stock

from app.core.errors import NotConnectedError, UpstreamTimeoutError
from app.core.ib import ib_connection as conn_mod
from app.core.ib.ib_connection import ib_connection, ib_request
from app.core.ib.market_data import market_data
from app.services.market.market_service import market_service
from app.services.orders import position_service as position_mod
from app.services.orders.order_service import order_service
from app.services.orders.position_service import position_service
from conftest import api_request
from tests.orders.test_services import FakeIB, FakeTrade, _pos

# --- shared market-data subscriptions ---


class FakeTicker:
    def __init__(self):
        self.bid = self.ask = self.last = self.close = math.nan
        self.bidSize = self.askSize = self.lastSize = math.nan
        self.shortableShares = math.nan
        self.marketDataType = 1  # live, as IB reports it for the stream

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


def _fill_book_with_sizes(ticker):
    _fill_book(ticker)
    ticker.bidSize, ticker.askSize = Decimal("300"), Decimal("1200")  # ib_async 3: Decimal


def test_quote_carries_the_sizes_at_the_touch(mkt_ib):
    """bid_size / ask_size (shares) beside the prices: what an L1 imbalance or microprice is read
    from without a depth line; None for a side without a price."""
    mkt_ib(on_subscribe=_fill_book_with_sizes)
    quote = asyncio.run(market_service.get_contract_quote(SPY))
    assert (quote["bid_size"], quote["ask_size"]) == (300.0, 1200.0)
    assert isinstance(quote["bid_size"], float)


def test_quote_sizes_are_none_without_a_price(mkt_ib, monkeypatch):
    def ask_only(ticker):
        ticker.ask, ticker.askSize, ticker.bidSize = 101.0, Decimal("500"), Decimal("700")

    mkt_ib(on_subscribe=ask_only)

    async def no_bar(contract):
        return None

    monkeypatch.setattr(market_service, "_last_bar_close", no_bar)
    quote = asyncio.run(market_service.get_contract_quote(SPY))
    assert quote["bid"] is None and quote["bid_size"] is None and quote["ask_size"] == 500.0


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


def test_close_cancels_protective_stop_and_working_entry_first(close_ib):
    """A SELL stop left behind on a closed long would later open a short; a BUY still working
    (a partly filled bracket entry) would fill into a new long with no stop after the close."""
    aapl = Stock("AAPL", "", "USD", conId=265598)
    other = Stock("MSFT", "", "USD", conId=272093)
    ib = close_ib([_pos(aapl, 10)])
    ib.resting = [
        _resting(aapl, "SELL", 50),  # protective stop -> cancel
        _resting(aapl, "BUY", 51),  # our entry's remainder, adds to the long -> cancel
        _resting(other, "SELL", 52),  # other symbol -> leave
    ]

    result = asyncio.run(position_service.close_position("AAPL"))

    assert ib.cancelled == [50, 51]
    assert result["cancelledOrders"] == [50, 51]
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


def test_close_refuses_when_the_stops_cancel_is_not_confirmed(close_ib):
    """A full-size close sent while the stop may still fill can oversell into a short: an
    unconfirmed cancel refuses the close (503, try again) and places nothing."""
    aapl = Stock("AAPL", "", "USD", conId=265598)
    ib = close_ib([_pos(aapl, 10)])
    ib.resting = [_resting(aapl, "SELL", 50)]

    def no_confirmation(trade):
        trade.orderStatus.status = "PendingCancel"

    ib.on_cancel = no_confirmation

    with pytest.raises(NotConnectedError, match=r"AAPL: not closed.*\[50\]"):
        asyncio.run(position_service.close_position("AAPL"))
    assert ib.placed == []


def test_close_sizes_from_the_position_as_it_stands_after_the_refresh(close_ib, monkeypatch):
    """Two closes of one position: the first filled while the second waited for the open-orders
    refresh. Sizing the second from what it read before would sell 10 again: short 10."""
    aapl = Stock("AAPL", "", "USD", conId=265598)
    ib = close_ib([_pos(aapl, 10)])

    async def first_close_fills(strict=False):
        ib._positions = []

    monkeypatch.setattr(order_service, "refresh_open_orders", first_close_fills)

    result = asyncio.run(position_service.close_position("AAPL"))

    assert result["status"] == "AlreadyFlat" and ib.placed == []


def test_two_closes_of_one_position_place_one_order(close_ib, monkeypatch):
    """Concurrent closes are serialized per contract: the second sees the first's fill."""
    aapl = Stock("AAPL", "", "USD", conId=265598)
    ib = close_ib([_pos(aapl, 10)])
    ib.next_status = "Filled"

    async def refresh(strict=False):
        await asyncio.sleep(0.01)

    real_place = ib.placeOrder

    def place_and_fill(contract, order):
        trade = real_place(contract, order)
        ib._positions = []  # the market order fills at once
        return trade

    real_session_order = position_mod.session_orders.session_order

    async def priced_slowly(*args):  # outside RTH the close is priced off a quote: an await
        await asyncio.sleep(0.02)
        return await real_session_order(*args)

    monkeypatch.setattr(order_service, "refresh_open_orders", refresh)
    monkeypatch.setattr(position_mod.session_orders, "session_order", priced_slowly)
    ib.placeOrder = place_and_fill

    async def run():
        return await asyncio.gather(
            position_service.close_position("AAPL"), position_service.close_position("AAPL")
        )

    results = asyncio.run(run())
    assert len(ib.placed) == 1
    assert sorted(r["status"] for r in results) == ["AlreadyFlat", "Filled"]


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
    lost = []
    conn.subscriptions_lost_callbacks = [lambda: lost.append(1)]
    conn._on_error(-1, 1102, "Restored, data maintained", None)
    assert conn.server_connected is True and lost == []
    conn._on_error(-1, 1101, "Restored, data lost", None)
    assert lost == [1] and conn.epoch == epoch  # the session goes on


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

    from app.core.ib.contracts import contracts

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


@pytest.mark.parametrize("asked, exits", [("gtc", "GTC"), ("DAY", "DAY"), (None, "DAY")])
def test_the_exits_of_a_bracket_can_outlive_the_day(bracket_ib, asked, exits):
    """A DAY stop ends at the close and leaves a position held overnight without one. The entry
    stays a DAY order: unfilled, it must not wait for tomorrow."""
    order = {"symbol": "AAPL", "action": "BUY", "quantity": 10, "limit_price": 100}
    order |= {"take_profit_price": 104, "stop_loss_price": 98}
    r = api_request("POST", "/orders/bracket", json=order | ({"exit_tif": asked} if asked else {}))
    assert r.status_code == 200, r.text
    assert [(o.orderType, o.action, o.tif) for o in bracket_ib.placed] == [
        ("LMT", "BUY", "DAY"),
        ("LMT", "SELL", exits),
        ("STP", "SELL", exits),
    ]


def test_an_exit_cannot_be_immediate_or_cancel(bracket_ib):
    order = {"symbol": "AAPL", "action": "BUY", "quantity": 1, "limit_price": 100}
    order |= {"stop_loss_price": 98, "exit_tif": "IOC"}
    assert api_request("POST", "/orders/bracket", json=order).status_code == 422
    assert bracket_ib.placed == []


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


def test_order_rows_show_the_oca_group_tws_renamed():
    """TWS renames a bracket's OCA group; a later order can join the group only under
    TWS's name. ib_async keeps TWS's copy of the order on trade.serverOrder (and syncs
    the stop state TWS manages into trade.order): GET /orders/{id} reports TWS's names."""
    from ib_async import IB, LimitOrder, OrderState, Trade
    from ib_async.order import OrderStatus as Status

    from app.services.orders.order_service import trade_info

    ib = IB()
    ours = LimitOrder("SELL", 2, 195, orderId=7, clientId=1, ocaGroup="bracket-6", ocaType=2)
    trade = Trade(Stock("AAPL"), ours, Status(7), [], [])
    ib.wrapper.trades[ib.wrapper.orderKey(1, 7, 0)] = trade
    assert trade_info(trade)["ocaGroup"] == "bracket-6"  # before TWS echoes it: ours

    echo = LimitOrder("SELL", 2, 195, orderId=7, clientId=1, ocaGroup="25660689", ocaType=2)
    echo.adjustedOrderType, echo.triggerPrice = "TRAIL", 202
    ib.wrapper.openOrder(7, Stock("AAPL"), echo, OrderState(status="PreSubmitted"))
    row = trade_info(trade)
    assert (row["ocaGroup"], row["ocaType"]) == ("25660689", 2)
    assert (row["adjustedOrderType"], row["triggerPrice"]) == ("TRAIL", 202)
    assert ours.ocaGroup == "bracket-6"  # what we sent stays as sent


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
    from app.core.orders.price_ticks import round_to_tick

    assert round_to_tick(price, mode) == expected


def test_orders_snap_to_valid_ticks(monkeypatch):
    ib = FakeIB([])
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)

    async def contract(symbol, exchange="SMART"):
        return Stock(symbol, exchange, "USD", conId=1)

    from app.core.ib.contracts import contracts

    monkeypatch.setattr(contracts, "stock", contract)

    async def run():
        await order_service.place_limit_order("PENNY", "BUY", 100, 0.512345)
        await order_service.place_stop_order("AAPL", "SELL", 1, 150.123)

    asyncio.run(run())
    (_, lmt), (_, stp) = ib.placed
    assert float(lmt.lmtPrice) == 0.5123 and float(stp.auxPrice) == 150.12


def test_line_budget_releases_idle_lines_then_refuses(mkt_ib, monkeypatch):
    """IBKR allows 100 simultaneous lines per account: at the budget the
    longest-idle lingering line is cancelled to make room, and when every line
    is in use the request fails (503) instead of asking IB for one more."""
    from app.core.errors import MarketDataError
    from app.core.ib import market_data as md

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
    from app.core.errors import MarketDataError
    from app.core.ib import market_data as md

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
    from app.core.ib import market_data as md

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
    from app.core.ib import market_data as md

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

    from app.core.ib import market_data as md

    mcp = Path(__file__).parents[2] / "mcp_server.py"
    share = int(re.search(r'IB_MAX_MKT_LINES", "(\d+)"', mcp.read_text()).group(1))
    assert md.MAX_LINES + 4 * share <= 90


def test_a_refused_depth_line_backs_off_instead_of_asking_every_poll(monkeypatch):
    """12-09: IB refused every book (error 309) while this backend held 1 of the 3 lines, and
    each poll asked again: 2,860 refused requests in 2.3 h. After a refusal the backend stays at
    the books it holds for DEPTH_BACKOFF (a book it holds keeps working), then asks IB once more."""
    from app.core.errors import MarketDataError
    from app.core.ib import market_data as md

    asked: list[int] = []

    class IB:
        def isConnected(self):
            return True

        def reqMktDepth(self, contract, numRows, isSmartDepth):
            asked.append(contract.conId)
            return SimpleNamespace(domBids=[], domAsks=[])

        def cancelMktDepth(self, contract, isSmartDepth=False):
            asked.append(-contract.conId)

    ib = IB()
    monkeypatch.setattr(md, "ib_connection", SimpleNamespace(get_ib=lambda: ib, epoch=1))
    budget = md._DepthBudget(3, 0.2, md.DEPTH_FULL)
    pool = md._DepthPool(budget)

    def c(con_id):
        return SimpleNamespace(conId=con_id, symbol=f"S{con_id}", exchange="SMART")

    async def run():
        async with pool.ticker(c(1), 10, True):  # the book this process holds
            async with pool.ticker(c(2), 10, True):
                budget.refused(c(2))  # IB: 309 for book 2, with only book 1 held here
            assert budget.limit == 1 and pool.active() == 1
            assert -2 not in asked, "cancelled a book IB never opened"
            for _ in range(5):  # every poll of book 2 in the backoff: refused here, not by IB
                with pytest.raises(MarketDataError, match="after IB refused a line"):
                    async with pool.ticker(c(2), 10, True):
                        pass
            assert asked == [1, 2], "asked IB again inside the backoff"
            async with pool.ticker(c(1), 10, True):  # the held book still reads
                pass
        budget._cap_until = 0.0  # DEPTH_BACKOFF later: IB is asked once more
        async with pool.ticker(c(2), 10, True):
            assert asked[-1] == 2 and budget.limit == 3
        budget.refused(c(3))  # a refusal with none held elsewhere: no book at all, at once
        async with pool.ticker(c(2), 10, True):  # ... except one already held
            pass
        pool.drop_all()
        budget.refused(c(4))
        assert budget.limit == 0
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with pytest.raises(MarketDataError):
            async with pool.ticker(c(5), 10, True):
                pass
        assert loop.time() - t0 < 0.5, "waited LINE_WAIT for a line IB won't give"

    asyncio.run(run())


def test_error_309_reaches_the_depth_budget(monkeypatch):
    from app.core.ib import market_data as md

    assert md.depth_lines.refused in ib_connection.depth_full_callbacks  # wired at import
    seen = []
    monkeypatch.setattr(ib_connection, "depth_full_callbacks", [seen.append])
    contract = SimpleNamespace(symbol="CNC", conId=13878278)
    ib_connection._on_error(
        442699, 309, "Max number (3) of market depth requests has been reached", contract
    )
    assert seen == [contract]


def test_a_lasting_depth_refusal_backs_off_longer_and_warns_once(monkeypatch, caplog):
    """12-10: another client held a depth line all day; the fixed 60 s back-off re-asked IB and
    logged a warning every minute (277). While each re-probe is refused the wait doubles up to
    DEPTH_BACKOFF_MAX and only the episode's first refusal warns; lines free for a while = a new
    episode, back to the short wait and one warning."""
    import logging

    from app.core.ib import market_data as md

    clock = [1000.0]
    monkeypatch.setattr(md.time, "monotonic", lambda: clock[0])
    budget = md._DepthBudget(3, 0.2, md.DEPTH_FULL)
    c = SimpleNamespace(conId=7, symbol="RKT")
    waits = []
    with caplog.at_level(logging.DEBUG, logger="app.core.ib.market_data"):
        for _ in range(7):  # refused at every re-probe, right after each wait ends
            budget.refused(c)
            waits.append(budget.backoff)
            assert budget.limit == 0
            clock[0] += budget.backoff - 1.0
            assert budget.limit == 0, "re-asked IB before the wait ended"
            clock[0] += 2.0
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert waits == [60.0, 120.0, 240.0, 480.0, 900.0, 900.0, 900.0]
        assert len(warnings) == 1 and budget.episode_refusals == 7
        assert budget.limit == 3  # the last wait is over
        clock[0] += 3600  # an hour with the lines free
        budget.refused(c)  # a new episode
        assert budget.backoff == md.DEPTH_BACKOFF and budget.episode_refusals == 1
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2
        end = budget._cap_until
        for _ in range(
            5
        ):  # refused again inside the 60 s wait (duplicate callbacks, requests in flight)
            clock[0] += 10.0
            budget.refused(c)
            assert budget._cap_until == end, "a refusal during the wait pushed its end out"
        assert budget.backoff == md.DEPTH_BACKOFF and budget.episode_refusals == 6
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2
        clock[0] = end + 1.0
        assert budget.limit == 3  # the wait ends on time


def test_a_depth_episode_ends_in_health_once_the_re_probe_is_not_refused(monkeypatch):
    """PR #401 kept the episode's refusal count and doubled wait until the NEXT refusal started a
    new episode, so after the lines came back /health depth_lines still showed the last episode
    (refusals 5, backoff_s 900). Once the re-probe after the wait draws no refusal for
    DEPTH_BACKOFF (the window in which a refusal still counts as the same episode) it reads 0 /
    DEPTH_BACKOFF; a refusal inside that window still continues the episode."""
    from app.core.ib import market_data as md

    clock = [1000.0]
    monkeypatch.setattr(md.time, "monotonic", lambda: clock[0])
    budget = md._DepthBudget(3, 0.2, md.DEPTH_FULL)
    c = SimpleNamespace(conId=7, symbol="RKT")
    for _ in range(3):  # refused at each re-probe: waits 60, 120, 240
        budget.refused(c)
        clock[0] += budget.backoff + 1.0
    assert (budget.episode_refusals, budget.backoff) == (3, 240.0)  # re-probing now
    clock[0] += md.DEPTH_BACKOFF - 2.0
    assert (budget.episode_refusals, budget.backoff) == (3, 240.0)  # still inside the window
    clock[0] += 2.0  # the re-probe went unrefused: the episode is over
    assert (budget.episode_refusals, budget.backoff) == (0, md.DEPTH_BACKOFF)
    assert budget.limit == 3
    budget.refused(c)  # a later refusal is a new episode, as before
    assert (budget.episode_refusals, budget.backoff) == (1, md.DEPTH_BACKOFF)
    clock[0] += md.DEPTH_BACKOFF + 1.0  # refused again at its re-probe: the same episode
    budget.refused(c)
    assert (budget.episode_refusals, budget.backoff) == (2, 2 * md.DEPTH_BACKOFF)
