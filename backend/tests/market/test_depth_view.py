"""The dashboard's order book: it shows only books already streaming and can never take one
of IBKR's 3 depth lines, nor keep a book its reader has left from being given up."""

import asyncio
from types import SimpleNamespace

import pytest

from app.core.errors import NotFoundError
from app.core.market.order_book import book_imbalance, microprice
from app.core.orders.order_tags import ORDER_REF
from conftest import api_request


def level(price, size, mm="ARCA"):
    return SimpleNamespace(price=price, size=size, marketMaker=mm)


@pytest.fixture
def depth(monkeypatch):
    """A real depth pool (cap 3, 0.2 s idle rule) on a fake IB whose books are filled."""
    from app.core.ib import market_data as md
    from app.services.market import market_service as market_mod

    log: list[tuple[str, int]] = []

    class IB:
        def isConnected(self):
            return True

        def reqMktDepth(self, contract, numRows, isSmartDepth):
            log.append(("sub", contract.conId))
            return SimpleNamespace(
                domBids=[level(10.00, 300, "NSDQ"), level(10.00, 100, "ARCA"), level(9.99, 200)],
                domAsks=[level(10.01, 100, "NSDQ"), level(10.02, 500)],
            )

        def cancelMktDepth(self, contract, isSmartDepth=False):
            log.append(("cancel", contract.conId))

    ib = IB()
    monkeypatch.setattr(md, "ib_connection", SimpleNamespace(get_ib=lambda: ib, epoch=1))
    monkeypatch.setattr(md, "LINE_WAIT", 1.0)
    pool = md._DepthPool(md._LineBudget(3, 0.2, md.DEPTH_FULL))
    monkeypatch.setattr(market_mod, "market_depth", pool)
    monkeypatch.setattr(market_mod, "SNAPSHOT_TIMEOUT", 0.0)
    monkeypatch.setattr(market_mod, "DEPTH_FILL_SECONDS", 0.0)
    ids = {"AAA": 1, "BBB": 2, "CCC": 3, "DDD": 4, "EEE": 5}

    async def stock(symbol, exchange="SMART"):
        return SimpleNamespace(conId=ids[symbol], symbol=symbol, exchange="SMART")

    monkeypatch.setattr(market_mod.contracts, "stock", stock)
    yield SimpleNamespace(pool=pool, log=log, service=market_mod.market_service)
    pool.drop_all()


async def algo_read(service, symbol, owner="algo:top_trade_rate"):
    token = ORDER_REF.set(owner)
    try:
        return await service.get_depth(symbol, 10)
    finally:
        ORDER_REF.reset(token)


def test_peek_never_subscribes(depth):
    with pytest.raises(NotFoundError, match="No book streaming for AAA"):
        asyncio.run(depth.service.peek_depth("AAA"))
    assert depth.log == [] and depth.pool.active() == 0


def test_peek_shows_a_streaming_book_with_who_reads_it(depth):
    async def run():
        await algo_read(depth.service, "AAA")
        await algo_read(depth.service, "AAA", None)  # a client without a tag
        book = await depth.service.peek_depth("AAA")
        active = depth.service.depth_streaming()
        return book, active

    book, active = asyncio.run(run())
    assert book["bids"][0] == {"price": 10.0, "size": 300.0, "exchange": "NSDQ"}
    assert book["spread"] == 0.01
    rows = (
        [{"price": r["price"], "size": r["size"]} for r in book["bids"]],
        [{"price": r["price"], "size": r["size"]} for r in book["asks"]],
    )
    assert book["imbalance"] == book_imbalance(*rows, 5, 0.6)  # the algos' own number
    # touch merged across exchanges: bid 400 @ 10.00, ask 100 @ 10.01
    assert book["microprice"] == pytest.approx((10.0 * 100 + 10.01 * 400) / 500)
    assert microprice(*rows) == book["microprice"]
    assert [b["symbol"] for b in active] == ["AAA"]
    assert set(active[0]["readers"]) == {"algo:top_trade_rate", "untagged"}
    assert depth.log == [("sub", 1)]  # one line, the algo's


def test_peeks_never_hold_a_book_its_reader_left(depth):
    """The dashboard polls a book every second; when the algo moves on, that book must
    still be the one given up for the algo's next symbol, and no 4th is ever asked for."""

    async def run():
        for s in ("AAA", "BBB", "CCC"):
            await algo_read(depth.service, s)
        stop = asyncio.Event()

        async def dashboard():
            while not stop.is_set():
                await depth.service.peek_depth("AAA")
                await asyncio.sleep(0.02)

        async def algos():  # BBB and CCC stay in use
            while not stop.is_set():
                await algo_read(depth.service, "BBB")
                await algo_read(depth.service, "CCC")
                await asyncio.sleep(0.02)

        tasks = [asyncio.create_task(dashboard()), asyncio.create_task(algos())]
        await asyncio.sleep(0.05)
        await algo_read(depth.service, "DDD")  # waits for AAA to go idle (peeks don't count)
        stop.set()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(run())
    assert ("cancel", 1) in depth.log and ("sub", 4) in depth.log
    assert depth.log.index(("cancel", 1)) < depth.log.index(("sub", 4))
    assert len([e for e in depth.log if e[0] == "sub"]) == 4 and depth.pool.active() == 3
    with pytest.raises(NotFoundError):
        asyncio.run(depth.service.peek_depth("AAA"))  # given up: the dashboard says so


def test_routes(monkeypatch):
    from app.services.market.market_service import market_service

    monkeypatch.setattr(market_service, "depth_streaming", lambda: [{"symbol": "SOXX"}])

    async def peek(symbol, num_rows):
        return {"symbol": symbol, "rows": num_rows}

    async def get(*a, **k):
        raise AssertionError("peek must not take the subscribing path")

    monkeypatch.setattr(market_service, "peek_depth", peek)
    monkeypatch.setattr(market_service, "get_depth", get)
    r = api_request("GET", "/market/depth/active")  # not read as the symbol "ACTIVE"
    assert r.status_code == 200 and r.json()["data"] == [{"symbol": "SOXX"}]
    r = api_request("GET", "/market/depth/soxx?peek=true&num_rows=10")
    assert r.json()["data"] == {"symbol": "SOXX", "rows": 10}


def test_book_recorder_names_its_reads():
    import os
    import sys

    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "..", "algo"))
    from tools import book_recorder

    rec = book_recorder.BookRecorder()
    assert rec.backend.headers == {"X-Order-Ref": "algo:book_recorder"}
    assert rec.backend.ledger is None
