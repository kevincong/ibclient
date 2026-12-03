"""Streams ib_async ends on an IB error (error 354 "not subscribed", 309, 101, ...).

ib_async 3 closes such a stream itself, before it reports the error: IB holds no line for it
any more. The pools must forget it without sending a cancel (ib_async logs an ERROR
"cancelMktData: No subscription" for each one: 121 of them on 2026-12-02 after option
quotes outside RTH), free its place in the line budget at once, and never hand its Ticker,
which will not update again, to the next reader. Driven through ib_async's real wrapper; only
the socket is stubbed."""

import asyncio
import logging
from types import SimpleNamespace

import pytest
from ib_async import IB, Option, Stock

from app.core import market_data as md
from app.core.ib_connection import ib_connection

OPT = Option("QQQ", "20270115", 695.0, "P", "SMART", conId=730433367)
SPY = Stock("SPY", "SMART", "USD", conId=756733)


@pytest.fixture
def ib(monkeypatch):
    ib = IB()
    ib.wrapper.clientId = 1
    ib.sent = []
    ids = iter(range(500, 10_000))
    ib.client.getReqId = lambda: next(ids)
    for name in ("reqMktData", "cancelMktData", "reqMktDepth", "cancelMktDepth"):
        setattr(ib.client, name, lambda *a, _n=name, **k: ib.sent.append((_n, a[0])))
    ib.isConnected = lambda: True
    monkeypatch.setattr(md, "ib_connection", SimpleNamespace(get_ib=lambda: ib, epoch=1))
    # IB's error, as ib_async hands it on: through the backend's own handler
    ib.streamErrorEvent += ib_connection._on_stream_error
    return ib


def pools(monkeypatch, *ps):
    monkeypatch.setattr(ib_connection, "stream_ended_callbacks", [p.stream_ended for p in ps])
    return ps


def req_id(ib, kind):
    return [rid for name, rid in ib.sent if name == kind][-1]


def no_subscription_errors(caplog):
    return [r for r in caplog.records if "No subscription" in r.getMessage()]


def test_an_idle_option_line_ib_ended_is_forgotten_without_a_cancel(ib, monkeypatch, caplog):
    budget = md._LineBudget(10)
    (options,) = pools(monkeypatch, md._OptionDataPool(budget))
    options.linger = 60.0

    async def run():
        async with options.ticker(OPT):
            pass
        assert budget.used() == 1
        ib.wrapper.error(req_id(ib, "reqMktData"), 354, "not subscribed", "")
        assert budget.used() == 0, "kept a line IB had freed"
        async with options.ticker(OPT) as t:  # asked again, a new Ticker
            assert [n for n, _ in ib.sent].count("reqMktData") == 2
            assert t is ib.ticker(OPT)
        options.drop_all()

    with caplog.at_level(logging.ERROR):
        asyncio.run(run())
    assert [n for n, _ in ib.sent].count("cancelMktData") == 1  # only the live second one
    assert no_subscription_errors(caplog) == []


def test_a_line_ended_while_read_is_dropped_on_release(ib, monkeypatch, caplog):
    budget = md._LineBudget(10)
    (stocks,) = pools(monkeypatch, md._MktDataPool(budget))
    stocks.linger = 60.0

    async def run():
        async with stocks.ticker(SPY):
            ib.wrapper.error(req_id(ib, "reqMktData"), 10089, "needs a subscription", "")
            assert stocks._subs[SPY.conId].dead  # the reader keeps its Ticker meanwhile
        assert budget.used() == 0

    with caplog.at_level(logging.ERROR):
        asyncio.run(run())
    assert ("cancelMktData" not in [n for n, _ in ib.sent]) and not no_subscription_errors(caplog)


def test_a_refused_book_leaves_the_same_symbols_quote_alone(ib, monkeypatch, caplog):
    """A stock's quote and its book share one Ticker: the stream's kind decides."""
    lines = md._LineBudget(10)
    stocks, books = pools(
        monkeypatch, md._MktDataPool(lines), md._DepthPool(md._LineBudget(3, 0, md.DEPTH_FULL))
    )
    stocks.linger = books.linger = 60.0

    async def run():
        async with stocks.ticker(SPY), books.ticker(SPY, 5, True):
            pass
        ib.wrapper.error(req_id(ib, "reqMktDepth"), 309, "max depth requests", "")
        assert books.active() == 0 and SPY.conId not in books._started
        assert stocks.active() == 1 and not stocks._subs[SPY.conId].dead
        stocks.drop_all()

    with caplog.at_level(logging.ERROR):
        asyncio.run(run())
    sent = [n for n, _ in ib.sent]
    assert "cancelMktDepth" not in sent and sent.count("cancelMktData") == 1
    assert no_subscription_errors(caplog) == []


def test_a_101_refusal_sends_no_cancel(ib, monkeypatch, caplog):
    budget = md._LineBudget(50)
    (stocks,) = pools(monkeypatch, md._MktDataPool(budget))
    stocks.linger = 60.0
    monkeypatch.setattr(ib_connection, "lines_full_callbacks", [budget.refused])
    ib.errorEvent += ib_connection._on_error

    async def run():
        async with stocks.ticker(SPY):
            ib.wrapper.error(req_id(ib, "reqMktData"), 101, "Max number of tickers", "")
        assert stocks.active() == 0

    with caplog.at_level(logging.ERROR):
        asyncio.run(run())
    assert "cancelMktData" not in [n for n, _ in ib.sent]
    assert no_subscription_errors(caplog) == []


def test_a_warning_ends_nothing(ib, monkeypatch):
    (stocks,) = pools(monkeypatch, md._MktDataPool(md._LineBudget(10)))
    stocks.linger = 60.0

    async def run():
        async with stocks.ticker(SPY):
            pass
        ib.wrapper.error(req_id(ib, "reqMktData"), 10167, "displaying delayed data", "")
        assert stocks.active() == 1 and not stocks._subs[SPY.conId].dead
        stocks.drop_all()

    asyncio.run(run())


def test_the_backend_pools_listen_to_ended_streams():
    from app.core import market_data

    assert {f.__self__ for f in ib_connection.stream_ended_callbacks} >= {
        market_data.market_data,
        market_data.option_data,
        market_data.market_depth,
    }
