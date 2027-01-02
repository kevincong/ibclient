"""scripts/algo_smoke.py on a fake IB behind the real backend: the algos' restarts and closes in a stock that
is also held by hand, end to end. The script itself does the same with paper orders on TWS."""

import asyncio
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from ib_async import Stock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import algo_smoke
import paper_checks

import main
import utils.client as client_module
from app.core import clock
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection
from app.core.market_calendar import NY
from app.services.market import data_feed
from app.services.market.market_service import market_service
from app.services.orders import order_service, position_service
from tests.agent_desk.test_agents_workflow import Broker
from utils import BackendClient, OwnershipLedger, run_logger

CHECKS = 37
MORNING = datetime(
    2026, 12, 21, 10, 30, tzinfo=NY
).timestamp()  # the algos close another way at night


class FakeIB(Broker):
    """An IB that also lists its fills, fills a stop placed past the market at once, leaves a limit far from
    it working, and forgets what its finished orders filled when the backend reconnects, as IB does."""

    def __init__(self):
        super().__init__(["DU1"])
        self.client.getReqId = iter(range(1, 999)).__next__
        self.done = []

    def placeOrder(self, contract, order):
        kind, order.orderType = order.orderType, "resting"  # ``Broker`` would fill any limit
        trade = super().placeOrder(contract, order)
        order.orderType = kind
        if kind == "LMT":
            now = abs(float(order.lmtPrice) / self.price - 1) < 0.05
        else:
            past = kind == "STP" and (order.auxPrice > self.price) == (order.action == "SELL")
            now = kind == "MKT" or past
        if now:
            self.fill(trade)
        return trade

    def fill(self, trade):
        order, status, shares = trade.order, trade.orderStatus, float(trade.order.totalQuantity)
        status.status, status.filled, status.avgFillPrice = "Filled", shares, self.price
        side = 1 if order.action == "BUY" else -1
        self.held += side * shares
        execution = SimpleNamespace(
            execId=f"x{len(self.done)}", time=clock.now(UTC), acctNumber="DU1", shares=shares,
            side="BOT" if side > 0 else "SLD", price=self.price, orderId=order.orderId, clientId=1,
            orderRef=order.orderRef, permId=order.orderId, exchange="NYSE", lastLiquidity=2,
        )  # fmt: skip
        report = SimpleNamespace(execId=execution.execId, commissionAndFees=1.0, realizedPNL=0.0)
        fill = SimpleNamespace(
            contract=trade.contract,
            execution=execution,
            commissionReport=report,
            time=execution.time,
        )
        trade.fills.append(fill)
        self.done.append(fill)

    def fills(self):
        return list(self.done)

    async def reqExecutionsAsync(self):
        return self.fills()

    async def reconnect(self):
        for trade in self.sent:
            order, status = trade.order, trade.orderStatus
            if trade.isDone() and status.filled is not None:
                order.filledQuantity = status.filled
                order.totalQuantity = 0 if status.status == "Filled" else order.totalQuantity
                status.filled = status.remaining = status.avgFillPrice = None


@pytest.fixture
def smoke(monkeypatch, tmp_path, capsys):
    """``smoke()``: (the report's lines, the fake IB, the fills left out of the scorecard)."""
    ib = FakeIB()

    async def stock(symbol, exchange="SMART"):
        return Stock(symbol, exchange, "USD", conId=7)

    async def quote(symbol):
        return {
            "symbol": symbol,
            "bid": 99.98,
            "ask": 100.02,
            "last": 100.0,
            "spread_pct": 0.0004,
            "live": True,
        }

    async def history(symbol, *args, **kwargs):
        return []

    monkeypatch.setattr(contracts, "stock", stock)
    monkeypatch.setattr(market_service, "get_quote", quote)
    monkeypatch.setattr(market_service, "get_history", history)
    monkeypatch.setattr(ib_connection, "ib", ib)
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    monkeypatch.setattr(ib_connection, "mode", "paper_trading")
    monkeypatch.setattr(data_feed, "market_data_status", lambda: {"live": True})
    monkeypatch.setattr(data_feed, "schedule_probe", lambda: None)
    monkeypatch.setattr(client_module, "POSITIONS_PAUSE", 0.001)
    monkeypatch.setattr(position_service, "POSITIONS_LAG_S", 0)  # the fake IB's list never lags
    monkeypatch.setattr("utils.fills.EXIT_FILL_PAUSE", 0)
    monkeypatch.setattr(algo_smoke.Smoke, "pause", 0.001)
    monkeypatch.setattr(run_logger, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(algo_smoke, "EXCLUDED", str(tmp_path / "excluded.json"))
    for module in algo_smoke.CLASSES:  # the script sets these for its own process
        for name in ("log", "ORDER_REF", "SYMBOLS", "LONG_SYMBOL", "SYMBOL", "DISASTER_STOP_PCT"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, getattr(module, name))

    real_sleep = asyncio.sleep
    monkeypatch.setattr(paper_checks.asyncio, "sleep", lambda s: real_sleep(min(s, 0.01)))

    def run():
        async def go():
            cut = asyncio.Event()

            def connect(owner):
                client = BackendClient(lambda line: None, owner=owner)
                line = algo_smoke.Line(cut, httpx.ASGITransport(app=main.app))
                client.http = httpx.AsyncClient(transport=line, base_url="http://test")
                return client

            report = algo_smoke.Report()
            await algo_smoke.smoke(algo_smoke.Smoke(report, connect, cut, "XYZ", ib.reconnect))
            return report.failed

        failed = asyncio.run(go())
        lines = [x for x in capsys.readouterr().out.splitlines() if x[:4] in ("PASS", "FAIL")]
        assert failed == sum(x.startswith("FAIL") for x in lines)
        return lines, ib, json.loads((tmp_path / "excluded.json").read_text())

    started = time.monotonic()
    clock.use(lambda: MORNING + time.monotonic() - started)
    yield run
    clock.use(None)


def test_all_of_it_goes_through_and_ends_flat(smoke):
    lines, ib, excluded = smoke()
    assert [x for x in lines if x.startswith("FAIL")] == [] and len(lines) == CHECKS
    assert ib.held == 0 and ib.openTrades() == []
    assert (len(ib.sent), len(ib.done)) == (49, 30), "the numbers in the script's text and the docs"
    assert len(excluded) == len(ib.done) and "algo smoke test" in excluded[0]["reason"]


async def nothing(*args, **kwargs):
    return None


async def yes(*args):
    return True


async def all_of_them(self, pos):
    return pos.shares


def class_of(module):
    return getattr(module, algo_smoke.CLASSES[module])


def whole_position(close):
    async def everything(self, symbol, shares=None):
        return await close(self, symbol)

    return everything


@pytest.mark.parametrize(
    "owner, name, broken, says",
    [
        (BackendClient, "adopt_exit_order", nothing, "vwap: started in an outage"),
        (BackendClient, "close_symbol", whole_position(BackendClient.close_symbol), "its close"),
        (OwnershipLedger, "cap", lambda *args: None, "it owns nothing then"),
        (class_of(algo_smoke.ofi), "_held", all_of_them, "isn't sold again"),
        (class_of(algo_smoke.vwap), "_release_stop", yes, "one working at a time"),
    ],
    ids=["second-stop", "whole-position", "ledger", "sold-again", "stop-beside-a-stop"],
)
def test_it_notices_a_fault_and_still_ends_flat(smoke, monkeypatch, owner, name, broken, says):
    monkeypatch.setattr(owner, name, broken)
    lines, ib, _ = smoke()
    assert any(x.startswith("FAIL") and says in x for x in lines), lines
    assert lines[-1].startswith("PASS  left flat") and ib.held == 0 and ib.openTrades() == []


def test_it_notices_an_order_that_forgot_its_fills(smoke, monkeypatch):
    """Without the count of a finished order ORB can't tell that its stop sold everything."""

    def forgets(trade):
        return progress(trade) | ({"filled": 0.0} if trade.orderStatus.filled is None else {})

    progress = order_service._progress
    monkeypatch.setattr(order_service, "_progress", forgets)
    lines, _, _ = smoke()
    first = next(x for x in lines if x.startswith("FAIL"))
    assert first.startswith("FAIL  orb: its close sells")


def test_what_breaks_midway_is_reported_and_cleaned_up(smoke, monkeypatch):
    monkeypatch.setattr(BackendClient, "place_trailing", None)
    lines, ib, _ = smoke()
    assert lines[-2].startswith("FAIL  stopped: TypeError")
    assert lines[-1].startswith("PASS  left flat") and ib.held == 0 and ib.openTrades() == []


@pytest.mark.parametrize(
    "held, orders, why",
    [({"XYZ": {"position": 5}}, [], "is held"), ({}, [{"symbol": "XYZ"}], "has orders working")],
)
def test_it_refuses_a_stock_somebody_uses(monkeypatch, held, orders, why):
    """Ending flat would close the position and cancel the order."""
    answers = {"get": {}, "quote": {"live": True, "bid": 50.0}}
    answers |= {"positions_or_none": held, "open_orders_answered": orders}
    client = SimpleNamespace()
    for name, value in answers.items():

        async def answer(*args, value=value):
            return value

        setattr(client, name, answer)
    monkeypatch.setattr(paper_checks, "check_health", lambda health: [])
    assert asyncio.run(paper_checks.refusal(client, "XYZ")) == [f"XYZ {why}"]


FINE = {"mode": "paper_trading", "accounts": ["DU1"], "ib_connected": True, "session": "RTH", "market_data": {"live": True}}  # fmt: skip


def test_no_test_order_in_an_algos_stock_or_without_a_live_price():
    class Desk:
        owned, bid, live = {}, 30.0, True

        async def get(self, path):
            return FINE if path == "/health" else {"data": [{"key": "orb", "owned": self.owned}]}

        async def positions_or_none(self):
            return {}

        async def open_orders_answered(self):
            return []

        async def quote(self, symbol):
            return {"live": self.live, "bid": self.bid}

    desk = Desk()
    refused = lambda: asyncio.run(paper_checks.refusal(desk, "KO"))  # noqa: E731
    assert refused() == []
    desk.owned = {"KO": 5}
    assert refused() == ["KO is an algo's"]
    desk.owned = {}
    for desk.bid, desk.live in ((30.0, False), (4.0, True), (101.0, True), (None, True)):
        assert refused() == ["KO has no live price between $5 and $100"]


@pytest.mark.parametrize("goes", [True, False])
def test_the_end_of_a_test_cancels_what_is_left_and_says_if_it_stays(monkeypatch, capsys, goes):
    class Desk:
        orders, cancelled = [{"orderId": 9, "symbol": "KO"}, {"orderId": 8, "symbol": "PEP"}], []

        async def positions_or_none(self):
            return {}

        async def open_orders_answered(self):
            return self.orders

        async def cancel(self, order_id):
            self.cancelled.append(order_id)
            if goes:
                self.orders = [o for o in self.orders if o["orderId"] != order_id]

    monkeypatch.setattr(paper_checks.asyncio, "sleep", nothing)
    report, desk = paper_checks.Report(), Desk()
    asyncio.run(paper_checks.flat(report, desk, "KO"))
    assert desk.cancelled == [9] and report.failed == (0 if goes else 1)
    assert ("PASS" if goes else "FAIL") in capsys.readouterr().out
