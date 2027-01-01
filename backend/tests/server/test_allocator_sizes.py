"""The allocator's size in what each algo buys. ORB, VWAP, gap, top trade rate and order flow: test_algo_replay.py;
RSI and low-close rebound: test_allocator.py; pairs: test_pairs_*.py; news: test_failed_steps_ttr_soxl_news.py; the
rest here, on their own tests' desks."""

# ruff: noqa: F401, F811 - the fixtures of other files

import etf_dual_momentum_algo as dm
import option_regime_algo as ora
import pytest
import soxl_after_fall_algo as sx

import tests.strategies.test_month_end_treasury as month_end
import tests.strategies.test_soxl_after_fall as soxl
from tests.agent_desk.test_release_orders import FRIDAY, Desk, log, says, whole_day
from tests.algo_shared.test_daily_algos_edges import do, quote, sent
from tests.strategies.test_option_regime import desk, run
from tests.strategies.test_soxl_after_fall import algo
from utils import BackendClient

SIZES = [1.0, 0.5]


@pytest.fixture(params=SIZES)
def size(request, monkeypatch):
    async def answer(self):
        return request.param

    monkeypatch.setattr(BackendClient, "size_today", answer)
    return request.param


def test_dual_momentum(broker, monkeypatch, size):
    quote(broker, "SPY")
    a = dm.EtfDualMomentumAlgo()
    do(broker, a, lambda: a._buy_target("SPY"))
    assert sent(broker) == [("SPY", "BUY", int(dm.TARGET_NOTIONAL * size // 100.06))]


def test_month_end(broker, monkeypatch, size):
    d = month_end.Desk(broker, monkeypatch)
    d.cycle(month_end.ENTRY, 15, 46)
    assert [o["quantity"] for o in d.mocs("BUY")] == [int(month_end.met.NOTIONAL * size // 57.01)]


def test_soxl(broker, algo, size):
    soxl.cycles(algo, 2)
    [order] = broker.orders_of("limit", "BUY")
    assert order["quantity"] == int(sx.TARGET_NOTIONAL * size // 30.42)


def test_options_by_their_largest_loss(desk, size):
    a = desk.make_algo()
    run(a._cycle())
    run(a._cycle())
    [trade] = a.book.trades
    risked = trade.max_loss * trade.quantity
    assert ora.RISK_PER_TRADE * size * 0.5 < risked <= ora.RISK_PER_TRADE * size + 15


def test_an_agent(tmp_path, size):
    d = Desk(tmp_path, whole_day(110, 111), says())
    d.until(FRIDAY.replace(hour=7, minute=5))
    assert d.held == {"XYZ": {1.0: 9, 0.5: 4}[size]}  # $1,000 or $500 at about 110
    assert d.working[0][2] == d.held["XYZ"], "its stop covers what was bought"


@pytest.mark.parametrize("size", [1.5], indirect=True)
def test_a_larger_size_raises_no_cap(tmp_path, size):
    """The agent may hold $1,000 of a stock, whatever the size."""
    d = Desk(tmp_path, whole_day(110, 111), says())
    d.until(FRIDAY.replace(hour=7, minute=5))
    assert d.held == {"XYZ": 9}
