"""RSI pullback, dual momentum and the month-end trade when their one order of the day doesn't go through: they
act once a day (or a month) in a window of minutes, so what is tried again, and what isn't, decides whether a
position is opened twice, never closed, or forgotten."""

import asyncio
from datetime import datetime

import etf_dual_momentum_algo as dm
import month_end_treasury_algo as metr
import pytest
import rsi_pullback_algo as rsi

from app.core.market_calendar import NY

DECIDE = datetime(2026, 12, 23, 15, 52, tzinfo=NY)


def quote(broker, symbol, bid=99.99, ask=100.01, last=100.0, spread=0.0002):
    broker.quotes[symbol] = {
        "symbol": symbol,
        "bid": bid,
        "ask": ask,
        "last": last,
        "spread_pct": spread,
    }


def hold(broker, algo, symbol, shares):
    broker.positions[symbol] = {
        "symbol": symbol,
        "position": shares,
        "avgCost": 99.0,
        "marketPrice": 100.0,
    }
    algo.backend.ledger.add(symbol, shares - algo.backend.ledger.shares(symbol))


def do(broker, algo, step):
    algo.backend.http = broker.client()
    algo.backend._data_checked_at = float("-inf")  # the live-data answer is kept for some seconds

    async def run():
        out = await step()
        await algo.backend.aclose()
        return out

    return asyncio.run(run())


def sent(broker):
    return [(o["symbol"], o["action"], o["quantity"]) for o in broker.orders_of("limit")]


def daily(closes):
    return [
        {"date": f"d{i}", "open": c, "high": c + 1, "low": c - 1, "close": c}
        for i, c in enumerate(closes)
    ]


UP = [100 + 0.1 * i for i in range(210)]
DIP = [
    *UP,
    UP[-1] - 2,
    UP[-1] - 4,
]  # over its 200-day average, RSI(2) near 0, under its 5-day average


# ---- RSI pullback


@pytest.fixture
def pullback(broker, monkeypatch):
    said: list[str] = []
    monkeypatch.setattr(rsi, "log", said.append)
    monkeypatch.setattr(rsi, "now_ny", lambda: DECIDE)
    monkeypatch.setattr(rsi, "SYMBOLS", ["SPY"])
    algo = rsi.RsiPullbackAlgo()
    algo.said = said
    broker.history["SPY"] = daily(DIP)
    quote(broker, "SPY")
    return algo


def test_rsi_sells_after_its_last_session_whatever_the_price(broker, pullback):
    hold(broker, pullback, "SPY", 20)
    pullback.held = {"SPY": rsi.MAX_HOLD_DAYS - 1}
    do(broker, pullback, pullback._cycle)
    assert sent(broker) == [] and pullback.held == {"SPY": rsi.MAX_HOLD_DAYS}
    pullback._decided_day = None
    do(broker, pullback, pullback._cycle)
    assert sent(broker) == [("SPY", "SELL", 20)] and pullback.held == {}


def test_rsi_sells_the_rest_when_a_sale_fills_in_part(broker, pullback):
    hold(broker, pullback, "SPY", 20)
    pullback.held, broker.fill_qty = {"SPY": rsi.MAX_HOLD_DAYS}, 12
    do(broker, pullback, pullback._cycle)
    assert pullback.held and pullback._decided_day is None  # the day isn't done
    broker.fill_qty = None
    do(broker, pullback, pullback._cycle)
    assert sent(broker) == [("SPY", "SELL", 20), ("SPY", "SELL", 8)] and pullback.held == {}


def test_rsi_forgets_what_was_sold_by_hand(broker, pullback):
    pullback.held = {"SPY": rsi.MAX_HOLD_DAYS}
    do(broker, pullback, pullback._cycle)
    assert sent(broker) == [] and pullback.held == {} and pullback._decided_day == DECIDE.date()


@pytest.mark.parametrize(
    ("what", "tried_again"),
    [
        ("no quote", True),
        ("no ask", True),
        ("wide spread", True),
        ("no fill", True),
        ("unread positions", None),
        ("delayed data", True),
        ("a share costs too much", False),
        ("short history", False),
    ],
)
def test_rsi_tries_an_entry_again_unless_it_cannot_ever_work_today(
    broker, pullback, what, tried_again
):
    if what == "no quote":
        broker.quotes.clear()
    elif what == "no ask":
        quote(broker, "SPY", ask=None)
    elif what == "wide spread":
        quote(broker, "SPY", spread=0.002)
    elif what == "no fill":
        broker.fill_all = False
    elif what == "delayed data":
        broker.data_live = False
    elif what == "a share costs too much":
        quote(broker, "SPY", bid=2999.0, ask=3000.0)
    elif what == "short history":
        broker.history["SPY"] = daily(UP[:150])
    do(broker, pullback, pullback._cycle)
    if what == "unread positions":  # an entry doesn't need them: it buys
        assert pullback.held == {"SPY": 1}
        return
    assert pullback.held == {} and (pullback._decided_day is None) is tried_again


# ---- dual momentum


@pytest.fixture
def momentum(broker, monkeypatch):
    said: list[str] = []
    monkeypatch.setattr(dm, "log", said.append)
    monkeypatch.setattr(dm, "now_ny", lambda: DECIDE)
    monkeypatch.setattr(dm, "EXIT_PNL_READS", 1)
    algo = dm.EtfDualMomentumAlgo()
    algo.said = said
    for symbol in ("SCHX", "EFA", "IEF"):
        quote(broker, symbol)
    return algo


def test_dual_momentum_buys_nothing_while_it_still_holds_the_old_fund(broker, momentum):
    hold(broker, momentum, "SCHX", 20)
    momentum.holding, momentum._decided_day, broker.fill_qty = "SCHX", DECIDE.date(), 5
    do(broker, momentum, lambda: momentum._rebalance("EFA"))
    assert sent(broker) == [("SCHX", "SELL", 20)] and momentum.holding == "SCHX"
    assert momentum._decided_day is None  # decided again next cycle
    broker.fill_qty = None
    do(broker, momentum, lambda: momentum._rebalance("EFA"))
    assert sent(broker)[1:] == [
        ("SCHX", "SELL", 15),
        ("EFA", "BUY", int(dm.TARGET_NOTIONAL // 100.06)),
    ]
    assert momentum.holding == "EFA"


@pytest.mark.parametrize("what", ["no fill", "no quote", "wide spread"])
def test_dual_momentum_tries_a_missed_buy_again(broker, momentum, what):
    momentum._decided_day = DECIDE.date()
    if what == "no fill":
        broker.fill_all = False
    elif what == "no quote":
        broker.quotes.clear()
    else:
        quote(broker, "EFA", spread=0.01)
    do(broker, momentum, lambda: momentum._rebalance("EFA"))
    assert momentum.holding is None and momentum._decided_day is None


@pytest.mark.parametrize("what", ["the same fund", "delayed data", "unread positions"])
def test_dual_momentum_leaves_things_alone(broker, momentum, what):
    hold(broker, momentum, "SCHX", 20)
    momentum.holding = "SCHX"
    broker.data_live, broker.positions_fail = what != "delayed data", what == "unread positions"
    do(broker, momentum, lambda: momentum._rebalance("SCHX" if what == "the same fund" else "EFA"))
    assert sent(broker) == [] and momentum.holding == "SCHX"


def test_dual_momentum_moves_on_from_a_fund_sold_by_hand(broker, momentum):
    momentum.holding = "SCHX"
    do(broker, momentum, lambda: momentum._rebalance("EFA"))
    assert [o[:2] for o in sent(broker)] == [("EFA", "BUY")] and momentum.holding == "EFA"


def test_dual_momentum_prices_off_the_last_trade_without_a_touch(broker, momentum):
    quote(broker, "EFA", bid=None, ask=None, last=80.0, spread=None)
    price = do(broker, momentum, lambda: momentum._limit_price("EFA", "BUY"))
    assert price == round(80.0 * (1 + dm.LIMIT_SLIPPAGE_PCT), 2)
    quote(broker, "EFA", bid=None, ask=None, last=None, spread=None)
    assert do(broker, momentum, lambda: momentum._limit_price("EFA", "BUY")) is None


# ---- month end


@pytest.mark.parametrize(
    ("what", "again"),
    [("delayed data", True), ("no ask", True), ("unread positions", True), ("a share costs too much", True), ("nothing", False)],
)  # fmt: skip
def test_the_month_end_buy_is_sent_once_and_only_when_it_can_see(broker, monkeypatch, what, again):
    monkeypatch.setattr(metr, "now_ny", lambda: DECIDE)
    algo = metr.MonthEndTreasuryAlgo()
    quote(broker, metr.SYMBOL, bid=59.99, ask=60.0)
    if what == "delayed data":
        broker.data_live = False
    elif what == "no ask":
        quote(broker, metr.SYMBOL, ask=None)
    elif what == "unread positions":
        broker.positions_fail = True
    elif what == "a share costs too much":
        quote(broker, metr.SYMBOL, ask=metr.NOTIONAL + 1)
    do(broker, algo, lambda: algo._enter(DECIDE.date()))
    orders = broker.orders_of("on-close", "BUY")
    assert [o["quantity"] for o in orders] == ([] if again else [int(metr.NOTIONAL // 60)])
    assert bool(algo._state.load(DECIDE.date())) is not again  # a saved record means: never twice
