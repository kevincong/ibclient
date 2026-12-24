"""A restart keeps the stop already working, and a failed positions read is never taken for flat.

Until 2026-12-23 a restart of VWAP, news or order flow left the old stop working beside a new sell
(both filling = a short), a failed read at startup left the positions unmanaged for the whole run, and
one right after an entry cancelled the new position's stop."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import etf_dual_momentum_algo as dm
import gap_continuation_algo as gap
import news_sentiment_algo as news
import opening_range_breakout_algo as orb
import order_flow_imbalance_algo as ofi
import pairs_stat_arb_algo as pairs
import pytest
import rsi_pullback_algo as rsi
import soxl_soxs_momentum_algo as soxl
import top_trade_rate_algo as ttr
import vwap_reversion_algo as vwap

import utils.client as client
from utils.market_hours import NY

NOW = datetime(2026, 7, 8, 13, 0, tzinfo=NY)
SYM = "SPY"
STOP_ID = 77


@pytest.fixture
def start(broker, monkeypatch):
    """``start(module, cls)``: an algo on the mock backend, its symbols just SYM."""
    monkeypatch.setattr(client, "POSITIONS_PAUSE", 0.01)

    def make(module, cls):
        monkeypatch.setattr(module, "now_ny", lambda: NOW)
        if hasattr(module, "SYMBOLS"):
            monkeypatch.setattr(module, "SYMBOLS", [SYM])
        algo = getattr(module, cls)()
        algo.backend.http = broker.client()
        return algo

    return make


def hold(broker, algo, shares=10, symbol=SYM, price=100.0):
    broker.positions[symbol] = {
        "symbol": symbol, "position": shares, "avgCost": 100.0, "marketPrice": price,
    }  # fmt: skip
    broker.quotes[symbol] = {
        "symbol": symbol, "bid": price - 0.01, "ask": price + 0.01, "last": price, "spread_pct": 0.0002,
    }  # fmt: skip
    algo.backend.ledger.add(symbol, shares)


def working(broker, algo, kind="STP", order_id=STOP_ID, level=95.0, **other):
    """An exit order of ``algo`` still working at IB."""
    row = {
        "orderId": order_id, "symbol": SYM, "action": "SELL", "quantity": 10, "remaining": 10, "filled": 0,
        "orderType": kind, "status": "PreSubmitted", "auxPrice": level,
        "orderRef": algo.backend.headers["X-Order-Ref"],
    } | other  # fmt: skip
    broker.open_orders.append(row)
    broker.orders.append({**row, "_kind": "working"})


# --- the stop already working ---


def test_vwap_keeps_its_working_stop(broker, start):
    algo = start(vwap, "VwapReversionAlgo")
    hold(broker, algo)
    working(broker, algo)
    asyncio.run(algo._reconcile())
    pos = algo.active[SYM]
    assert (pos.hard_stop_id, pos.stop_price) == (STOP_ID, 95.0)
    assert not broker.orders_of("stop") and not broker.cancelled


@pytest.mark.parametrize("other", [{"orderRef": "manual:dashboard"}, {"status": "PendingCancel"}])
def test_vwap_places_a_stop_when_none_of_its_own_works(broker, start, other):
    """A stop placed by hand isn't the algo's, and one being cancelled protects nothing."""
    algo = start(vwap, "VwapReversionAlgo")
    hold(broker, algo)
    working(broker, algo, **other)
    asyncio.run(algo._reconcile())
    (stop,) = broker.orders_of("stop", "SELL")
    assert algo.active[SYM].hard_stop_id == stop["orderId"]
    assert not broker.cancelled


def test_two_working_stops_become_one(broker, start):
    algo = start(vwap, "VwapReversionAlgo")
    hold(broker, algo)
    working(broker, algo, level=95.0)
    working(broker, algo, order_id=78, level=97.0)
    asyncio.run(algo._reconcile())
    assert algo.active[SYM].hard_stop_id == 78, "the tighter one stays"
    assert broker.cancelled == [STOP_ID]


def test_a_trail_is_kept_before_a_stop(broker, start):
    algo = start(news, "NewsSentimentAlgo")
    hold(broker, algo)
    working(broker, algo, level=95.0)
    working(broker, algo, "TRAIL", order_id=78, level=0.0)
    asyncio.run(algo._reconcile())
    assert algo.active[SYM].broker_trail_id == 78 and broker.cancelled == [STOP_ID]


def test_news_keeps_its_working_trail(broker, start):
    """The price is back under the $3 lock, but a trail is only ever placed above it."""
    algo = start(news, "NewsSentimentAlgo")
    hold(broker, algo, price=101.0)
    working(broker, algo, "TRAIL")

    async def run():
        await algo._reconcile()
        await algo._monitor()

    asyncio.run(run())
    pos = algo.active[SYM]
    assert pos.broker_trail_id == STOP_ID and pos.profit_locked
    assert not broker.orders_of("trailing-stop") and not broker.cancelled


def test_news_replaces_a_plain_stop_with_its_software_stop(broker, start):
    algo = start(news, "NewsSentimentAlgo")
    hold(broker, algo)
    working(broker, algo)
    asyncio.run(algo._reconcile())
    assert algo.active[SYM].broker_trail_id is None and broker.cancelled == [STOP_ID]


def test_order_flow_cancels_its_working_stop_before_it_sells_leftovers(broker, start):
    algo = start(ofi, "OrderFlowImbalanceAlgo")
    hold(broker, algo)
    working(broker, algo)
    asyncio.run(algo._reconcile())
    assert broker.cancelled == [STOP_ID] and SYM not in broker.positions
    paths = [r.url.path for r in broker.requests]
    assert paths.index(f"/orders/cancel/{STOP_ID}") < paths.index("/orders/limit")


# --- a failed read at startup ---

ALGOS = [
    (vwap, "VwapReversionAlgo", "active"),
    (news, "NewsSentimentAlgo", "active"),
    (orb, "OpeningRangeBreakoutAlgo", "active"),
    (gap, "GapContinuationAlgo", "active"),
    (ttr, "TopTradeRateAlgo", "active_positions"),
    (rsi, "RsiPullbackAlgo", "held"),
    (dm, "EtfDualMomentumAlgo", "holding"),
    (pairs, "PairsStatArbAlgo", "open_pairs"),
]


def reconcile(algo):
    return getattr(algo, "_reconcile_existing_positions", None) or algo._reconcile


def recovers(broker, algo, work):
    """Run ``work`` while /positions/ fails, let the backend come back a moment later."""

    async def run():
        broker.positions_fail = True
        task = asyncio.create_task(work())
        await asyncio.sleep(0.05)
        early = task.done()
        broker.positions_fail = False
        await asyncio.wait_for(task, 5)
        return early

    return asyncio.run(run())


@pytest.mark.parametrize("module, cls, book", ALGOS, ids=[a[1] for a in ALGOS])
def test_a_restart_waits_for_the_positions(broker, start, monkeypatch, module, cls, book):
    monkeypatch.setattr(dm, "RISK_SYMBOLS", [SYM, "EFA"])
    monkeypatch.setattr(pairs, "PAIRS", [(SYM, "QQQ")])
    algo = start(module, cls)
    hold(broker, algo)
    assert not recovers(broker, algo, reconcile(algo)), "it must not go on without them"
    assert getattr(algo, book), "adopted once the backend answers"


def test_order_flow_sells_leftovers_once_the_positions_are_read(broker, start):
    algo = start(ofi, "OrderFlowImbalanceAlgo")
    hold(broker, algo)
    assert not recovers(broker, algo, algo._reconcile)
    assert SYM not in broker.positions


def test_soxl_cancels_no_stop_until_the_positions_are_read(broker, start, monkeypatch):
    algo = start(soxl, "SoxlSoxsMomentumAlgo")
    hold(broker, algo, symbol="SOXL")
    working(broker, algo, symbol="SOXL")

    async def one_cycle():
        algo._running = False

    monkeypatch.setattr(algo, "_cycle", one_cycle)
    monkeypatch.setattr(soxl, "CYCLE_SECONDS", 0)
    monkeypatch.setattr(soxl, "CANCEL_CONFIRM_SECONDS", 0)
    seen = []

    async def work():
        await algo.run()

    async def run():
        broker.positions_fail = True
        task = asyncio.create_task(work())
        await asyncio.sleep(0.05)
        seen.extend(broker.cancelled)
        broker.positions_fail = False
        await asyncio.wait_for(task, 5)

    asyncio.run(run())
    assert seen == [] and broker.cancelled == [STOP_ID]


# --- a failed read later ---


@pytest.mark.parametrize(
    "module, cls, make",
    [
        (orb, "OpeningRangeBreakoutAlgo", lambda t: orb.ActivePosition(SYM, 10, 100.0, 98.0, t, hard_stop_id=STOP_ID)),
        (gap, "GapContinuationAlgo", lambda t: gap.ActivePosition(SYM, 1, 10, 100.0, 98.0, t, stop_id=STOP_ID)),
        (vwap, "VwapReversionAlgo", lambda t: vwap.ActivePosition(SYM, 10, 100.0, 105.0, 98.0, t, hard_stop_id=STOP_ID)),
        (news, "NewsSentimentAlgo", lambda t: news.ActivePosition(SYM, 10, 100.0, t, broker_trail_id=STOP_ID)),
    ],
    ids=["orb", "gap", "vwap", "news"],
)  # fmt: skip
def test_a_position_opened_since_the_last_read_survives_a_failed_one(
    broker, start, module, cls, make
):
    algo = start(module, cls)

    async def run():
        assert await algo.backend.positions_or_none() == {}
        hold(broker, algo)
        algo.active[SYM] = make(NOW - timedelta(minutes=5))
        broker.positions_fail = True
        await algo._cycle()

    asyncio.run(run())
    assert SYM in algo.active and not broker.cancelled and not broker.orders


@pytest.mark.parametrize("module, cls", [(rsi, "RsiPullbackAlgo"), (dm, "EtfDualMomentumAlgo")])
def test_a_daily_algo_doesnt_forget_a_holding_it_cant_read(broker, start, module, cls):
    algo = start(module, cls)
    hold(broker, algo)
    broker.positions_fail = True
    if module is rsi:
        algo.held[SYM] = 3
        assert asyncio.run(algo._sell(SYM, "test")) is False and algo.held == {SYM: 3}
    else:
        algo.holding = SYM
        asyncio.run(algo._rebalance("EFA"))
        assert algo.holding == SYM
    assert not broker.orders


def test_pairs_keeps_a_pair_whose_legs_it_cant_read(broker, start):
    algo = start(pairs, "PairsStatArbAlgo")
    algo.open_pairs[("XLK", "QQQ")] = SimpleNamespace(sym_a="XLK", sym_b="QQQ")
    broker.positions_fail = True
    asyncio.run(algo._cycle())
    assert algo.open_pairs and not broker.orders


def test_pairs_leaves_its_stock_book_undecided_while_the_positions_are_unknown(
    broker, start, monkeypatch
):
    """Taken for flat it would open every stock of the book a second time."""
    algo = start(pairs, "PairsStatArbAlgo")
    monkeypatch.setattr(algo, "_res_window", lambda: True)

    async def loaded():
        return True

    monkeypatch.setattr(algo, "_res_load_closes", loaded)
    broker.positions_fail = True
    asyncio.run(algo._res_decide())
    assert algo.res_decided_day is None and not broker.orders
    broker.positions_fail = False
    asyncio.run(algo._res_decide())
    assert algo.res_decided_day


def test_news_reads_no_headline_while_the_positions_are_unknown(broker, start):
    """A headline counts once: read now, it couldn't be bought and would be gone."""
    algo = start(news, "NewsSentimentAlgo")

    def headlines():
        return [r for r in broker.requests if "/news/" in r.url.path]

    broker.positions_fail = True
    asyncio.run(algo._cycle())
    assert not headlines()
    broker.positions_fail = False
    asyncio.run(algo._cycle())
    assert headlines()


def test_soxl_decides_nothing_while_its_holding_is_unknown(broker, start):
    algo = start(soxl, "SoxlSoxsMomentumAlgo")
    hold(broker, algo, symbol="SOXL")
    broker.positions_fail = True
    with pytest.raises(soxl.HoldingUnknown):  # run() waits for the next cycle
        asyncio.run(algo._cycle())
    asyncio.run(algo.flatten_owned())
    assert not broker.orders


def test_top_trade_rate_enters_nothing_while_the_positions_are_unknown(broker, start):
    algo = start(ttr, "TopTradeRateAlgo")
    broker.positions_fail = True
    assert asyncio.run(algo._held_symbols()) is None
