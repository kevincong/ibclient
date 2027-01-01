"""Arrival quotes: the bid / ask streaming when an order is sent, carried on its fills."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from backtest.performance import scorecard
from ib_async import (
    CommissionReport,
    Execution,
    Fill,
    LimitOrder,
    MarketOrder,
    Order,
    Stock,
    StopOrder,
)

from app.core.ib import market_data as md
from app.core.ib.ib_connection import ib_connection
from app.core.orders import arrivals
from app.services.orders.order_service import order_service


class FakeIB:
    def __init__(self, client_id=1):
        self.client = SimpleNamespace(clientId=client_id)
        self.next_id = 100

    def placeOrder(self, contract, order):
        if not order.orderId:
            self.next_id += 1
            order.orderId = self.next_id
        return SimpleNamespace(order=order, contract=contract)


def _ticker(bid, ask, age=0.5):
    return SimpleNamespace(bid=bid, ask=ask, time=datetime.now(UTC) - timedelta(seconds=age))


class _Lines(dict):
    books: dict


@pytest.fixture
def streaming(monkeypatch):
    """Which conIds the backend streams: {conId: ticker}."""
    lines = _Lines()
    monkeypatch.setattr(arrivals, "market_data", SimpleNamespace(peek=lambda c: lines.get(c.conId)))
    books: dict = {}  # conId -> open Level 2 book: streaming.books
    monkeypatch.setattr(
        arrivals, "market_depth", SimpleNamespace(peek=lambda c: books.get(c.conId))
    )
    lines.books = books
    arrivals.clear()
    yield lines
    arrivals.clear()


def test_market_and_limit_orders_keep_the_quote_streaming_when_sent(streaming):
    ib, spy = FakeIB(), Stock("SPY", "SMART", "USD", conId=1)
    streaming[1] = _ticker(500.0, 500.02, age=0.5)
    mkt = arrivals.place(ib, spy, MarketOrder("BUY", 1))
    lmt = arrivals.place(ib, spy, LimitOrder("SELL", 1, 501))
    for trade in (mkt, lmt):
        a = arrivals.lookup(1, trade.order.orderId)
        assert (
            a["bid"] == 500.0 and a["ask"] == 500.02 and a["age_s"] == pytest.approx(0.5, abs=0.2)
        )
    assert arrivals.lookup(2, mkt.order.orderId) is None  # another client's id space


def test_no_arrival_for_stops_bracket_children_or_unstreamed_names(streaming):
    ib = FakeIB()
    spy, qqq = Stock("SPY", "SMART", "USD", conId=1), Stock("QQQ", "SMART", "USD", conId=2)
    streaming[1] = _ticker(500.0, 500.02)
    stop = arrivals.place(ib, spy, StopOrder("SELL", 1, 490))
    child = arrivals.place(ib, spy, LimitOrder("SELL", 1, 510, parentId=7))
    cold = arrivals.place(ib, qqq, MarketOrder("BUY", 1))  # no line: nothing requested
    moc = arrivals.place(ib, spy, Order(action="SELL", totalQuantity=1, orderType="MOC"))
    assert all(arrivals.lookup(1, t.order.orderId) is None for t in (stop, child, cold, moc))


@pytest.mark.parametrize("bid,ask", [(float("nan"), 500.0), (500.0, -1.0), (501.0, 500.0)])
def test_a_one_sided_or_crossed_quote_is_no_arrival(streaming, bid, ask):
    streaming[1] = _ticker(bid, ask)
    trade = arrivals.place(FakeIB(), Stock("SPY", "SMART", "USD", conId=1), MarketOrder("BUY", 1))
    assert arrivals.lookup(1, trade.order.orderId) is None


def test_peek_reads_a_live_line_and_never_subscribes(monkeypatch):
    ib = SimpleNamespace(isConnected=lambda: True)
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    pool = md._MktDataPool()
    monkeypatch.setattr(pool, "_subscribe", lambda *a: pytest.fail("peek subscribed"))
    spy = Stock("SPY", "SMART", "USD", conId=1)
    assert pool.peek(spy) is None
    pool._session()
    ticker = _ticker(1.0, 1.01)
    pool._subs[1] = md._Sub(spy, ("SMART",), ticker)
    assert pool.peek(spy) is ticker
    pool._subs[1].dead = True
    assert pool.peek(spy) is None
    pool._subs[1].dead = False
    monkeypatch.setattr(ib_connection, "get_ib", lambda: SimpleNamespace())  # a new session
    assert pool.peek(spy) is None


def test_executions_carry_the_arrival_of_their_order(streaming, monkeypatch):
    ib = FakeIB(client_id=1)
    streaming[1] = _ticker(500.0, 500.02)
    trade = arrivals.place(ib, Stock("SPY", "SMART", "USD", conId=1), MarketOrder("BUY", 1))

    def fill(eid, client_id, order_id):
        ex = Execution(execId=eid, side="BOT", shares=1.0, price=500.02, orderId=order_id)
        ex.clientId = client_id
        return Fill(Stock("SPY", "SMART", "USD"), ex, CommissionReport(), None)

    async def req_executions():
        return [fill("A", 1, trade.order.orderId), fill("B", 101, trade.order.orderId)]

    fake = SimpleNamespace(reqExecutionsAsync=req_executions, wrapper=SimpleNamespace(fills={}))
    monkeypatch.setattr(ib_connection, "get_ib", lambda: fake)
    a, b = asyncio.run(order_service.get_executions())
    assert (a["arrivalBid"], a["arrivalAsk"]) == (500.0, 500.02) and a["arrivalAgeS"] is not None
    assert (b["arrivalBid"], b["arrivalAsk"], b["arrivalAgeS"]) == (None, None, None)


def test_a_later_save_without_arrivals_keeps_the_saved_ones(tmp_path):
    row = {
        "execId": "E1",
        "time": "2026-11-30T15:00:00+00:00",
        "commission": 1.0,
        "arrivalBid": 10.0,
        "arrivalAsk": 10.01,
        "arrivalAgeS": 0.2,
    }
    scorecard.save(str(tmp_path), [row])
    after_restart = row | {"arrivalBid": None, "arrivalAsk": None, "arrivalAgeS": None}
    scorecard.save(str(tmp_path), [after_restart | {"realizedPNL": 0.5}])
    [saved] = json.loads((tmp_path / "2026-11-30.json").read_text())
    assert saved["arrivalBid"] == 10.0 and saved["arrivalAgeS"] == 0.2
    assert saved["realizedPNL"] == 0.5  # the rest of the newer row is kept


def test_order_status_shows_its_arrival(streaming, monkeypatch):
    ib = FakeIB(client_id=1)
    streaming[1] = _ticker(500.0, 500.02)
    trade = arrivals.place(ib, Stock("SPY", "SMART", "USD", conId=1), MarketOrder("BUY", 1))
    trade.order.clientId = 1  # ib_async stamps its own client id on a placed order
    monkeypatch.setattr(ib_connection, "get_ib", lambda: SimpleNamespace(trades=lambda: [trade]))
    monkeypatch.setattr(
        "app.services.orders.order_service.trade_info", lambda t: {"orderId": t.order.orderId}
    )
    row = asyncio.run(order_service.get_order(trade.order.orderId))
    assert (row["arrivalBid"], row["arrivalAsk"]) == (500.0, 500.02)


def test_arrivals_survive_a_backend_reload(streaming):
    """11-30: a reload at 08:56 (a merged .py change) emptied memory and three pre-market
    fills lost their arrival. Each stamp is also appended to the day's file."""
    ib = FakeIB()
    streaming[1] = _ticker(500.0, 500.02)
    trade = arrivals.place(ib, Stock("SPY", "SMART", "USD", conId=1), MarketOrder("BUY", 1))
    arrivals.clear()  # what a reload does to the module's memory
    a = arrivals.lookup(1, trade.order.orderId)
    assert (a["bid"], a["ask"]) == (500.0, 500.02)
    [line] = (
        (arrivals.DIR / f"{arrivals.datetime.now(arrivals.NY).date()}.jsonl")
        .read_text()
        .splitlines()
    )
    assert json.loads(line)["order"] == trade.order.orderId


def test_another_process_lines_are_read_and_a_torn_line_is_skipped(streaming):
    """An MCP server stamps its own orders from its own process into the same file."""
    path = arrivals.DIR / f"{arrivals.datetime.now(arrivals.NY).date()}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"client": 101, "order": 7, "bid": 10.0, "ask": 10.01, "age_s": 0.3})
        + "\n"
        + '{"client": 101, "order": 8, "bi'  # a write in progress
    )
    assert arrivals.lookup(101, 7)["ask"] == 10.01
    assert arrivals.lookup(101, 8) is None


def test_a_disk_error_never_stops_an_order(streaming, monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setattr(arrivals, "DIR", blocker / "arrivals")  # mkdir fails: a file is in the way
    streaming[1] = _ticker(500.0, 500.02)
    trade = arrivals.place(FakeIB(), Stock("SPY", "SMART", "USD", conId=1), MarketOrder("BUY", 1))
    assert trade.order.orderId and arrivals.lookup(1, trade.order.orderId)["bid"] == 500.0


def _book(bids, asks, age=0.3):
    level = lambda p: SimpleNamespace(price=p, size=100.0)  # noqa: E731
    return SimpleNamespace(
        domBids=[level(p) for p in bids],
        domAsks=[level(p) for p in asks],
        time=datetime.now(UTC) - timedelta(seconds=age),
    )


def test_without_a_quote_line_the_open_depth_book_gives_the_arrival(streaming):
    """The order-flow algo prices off /market/depth and never asks /market/quote: 0 of its 4
    orders had an arrival on 11-30. The top of its open book stands in, marked "depth"."""
    soxx = Stock("SOXX", "SMART", "USD", conId=3)
    streaming.books[3] = _book([137.60, 137.59], [137.63, 137.64])
    trade = arrivals.place(FakeIB(), soxx, LimitOrder("BUY", 36, 137.65))
    a = arrivals.lookup(1, trade.order.orderId)
    assert (a["bid"], a["ask"], a["src"]) == (137.60, 137.63, "depth")
    assert arrivals.fields(1, trade.order.orderId)["arrivalSource"] == "depth"


def test_the_quote_line_wins_over_the_book_and_an_empty_book_is_no_arrival(streaming):
    spy, qqq = Stock("SPY", "SMART", "USD", conId=1), Stock("QQQ", "SMART", "USD", conId=2)
    streaming[1] = _ticker(500.0, 500.01)
    streaming.books[1] = _book([499.99], [500.03])
    streaming.books[2] = _book([], [600.0])  # one-sided: no arrival
    ib = FakeIB()  # one IB: distinct order ids
    a = arrivals.place(ib, spy, MarketOrder("BUY", 1))
    b = arrivals.place(ib, qqq, MarketOrder("BUY", 1))
    assert arrivals.lookup(1, a.order.orderId)["src"] == "quote"
    assert arrivals.lookup(1, b.order.orderId) is None


def test_a_saved_line_without_a_source_reads_as_quote(streaming):
    """Lines written before the source existed (11-30 morning) were all quote lines."""
    path = arrivals.DIR / f"{arrivals.datetime.now(arrivals.NY).date()}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"client": 1, "order": 9, "bid": 1.0, "ask": 1.01}) + "\n")
    assert arrivals.lookup(1, 9)["src"] == "quote"
