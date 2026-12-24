"""What keeps ORB, VWAP, gap and order flow out of a trade: delayed prices, a spread too wide to pay for, no
quote, a size below one share, an entry that didn't fill. Each algo first shows that it does enter when nothing
is wrong, protected by a stop, so a reason that no longer works can't pass for one that does."""

import asyncio
from collections import deque
from datetime import timedelta

import pytest
from test_algos import FAKE_NOW

SYMBOL = "TSLA"


def orb(monkeypatch):
    import opening_range_breakout_algo as m

    algo = m.OpeningRangeBreakoutAlgo()
    rng = m.OpeningRange(high=100.0, low=98.0, avg_volume=1000)
    algo.ranges[SYMBOL] = rng

    async def breakout():
        await algo._check_breakout(SYMBOL)

    return m, algo, breakout


def vwap(monkeypatch):
    import vwap_reversion_algo as m

    algo = m.VwapReversionAlgo()
    algo.stats = m.VwapStats(vwap=103.0, sigma=1.0, last=100.5, z=-2.5, rsi=10.0)

    async def stats(symbol):
        return algo.stats

    monkeypatch.setattr(algo, "_stats", stats)
    return m, algo, lambda: algo._try_enter(SYMBOL)


def gap(monkeypatch):
    import gap_continuation_algo as m

    algo = m.GapContinuationAlgo()
    algo.gappers = [m.GapCandidate(SYMBOL, 0.04, 3.0)]

    async def candidates():
        return algo.gappers

    monkeypatch.setattr(algo, "_candidates", candidates)
    return m, algo, lambda: algo._enter_gappers(set())


def flow(monkeypatch):
    import order_flow_imbalance_algo as m

    algo = m.OrderFlowImbalanceAlgo()
    algo.windows[SYMBOL] = deque([0.7] * 3)
    algo.read = m.BookRead(bid=100.49, ask=100.5, imbalance=0.8, microprice=100.498)
    return m, algo, lambda: algo._try_enter(SYMBOL, algo.read)


ALGOS = {"orb": orb, "vwap": vwap, "gap": gap, "flow": flow}


@pytest.fixture(params=ALGOS)
def desk(request, broker, monkeypatch):
    """(name, module, algo, its entry) with everything in place for a trade in TSLA at 100.50."""
    m, algo, enter = ALGOS[request.param](monkeypatch)
    monkeypatch.setattr(m, "now_ny", lambda: FAKE_NOW)
    algo.backend.http = broker.client()
    algo.backend._data_checked_at = float("-inf")
    broker.quotes[SYMBOL] = {
        "symbol": SYMBOL, "bid": 100.49, "ask": 100.5, "last": 100.5, "spread_pct": 0.0001,
    }  # fmt: skip
    broker.history[SYMBOL] = [
        {"date": str(FAKE_NOW - timedelta(minutes=1)), "open": 100, "high": 100.6, "low": 100, "close": 100.5, "volume": 9000}
    ]  # fmt: skip
    return request.param, m, algo, enter


def go(algo, enter):
    async def run():
        await enter()
        await algo.backend.aclose()

    asyncio.run(run())


def test_it_enters_with_a_stop_when_nothing_is_wrong(broker, desk):
    _, _, algo, enter = desk
    go(algo, enter)
    (entry,), (stop,) = broker.orders_of("limit", "BUY"), broker.orders_of("stop", "SELL")
    assert entry["quantity"] == stop["quantity"] == algo.active[SYMBOL].shares >= 1
    assert stop["stop_price"] < 100.5 < entry["limit_price"] < 100.8


@pytest.mark.parametrize("why", ["delayed", "wide", "too dear", "no fill", "refused"])
def test_it_stays_out(broker, desk, monkeypatch, why):
    name, m, algo, enter = desk
    if why == "delayed":
        broker.data_live = False
    elif why == "wide":
        broker.quotes[SYMBOL] |= {"bid": 98.0, "spread_pct": 0.025}
        if name == "flow":
            algo.read = m.BookRead(bid=98.0, ask=100.5, imbalance=0.8, microprice=100.0)
    elif why == "too dear":
        for size in ("TARGET_NOTIONAL", "NOTIONAL", "MAX_NOTIONAL"):
            if hasattr(m, size):
                monkeypatch.setattr(m, size, 50.0)
    elif why == "no fill":
        broker.fill_all = False
    else:
        broker.bracket_status = "Inactive"
        broker.fill_all = False
    go(algo, enter)
    assert algo.active == {}
    working = [o for o in broker.orders if o["orderId"] not in broker.cancelled]
    assert working == [] or why == "refused"


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"sigma": 0.01, "last": 102.97}, "too quiet a day to pay the costs"),
        ({"z": -1.9}, "not stretched enough"),
        ({"rsi": 30.0}, "not washed out"),
        ({"vwap": 100.6}, "already back at its target"),
        (None, "no session VWAP yet"),
    ],
)
def test_vwap_waits_for_a_real_dip(broker, monkeypatch, change, why):
    m, algo, enter = vwap(monkeypatch)
    algo.backend.http = broker.client()
    algo.backend._data_checked_at = float("-inf")
    broker.quotes[SYMBOL] = {
        "symbol": SYMBOL,
        "bid": 100.49,
        "ask": 100.5,
        "last": 100.5,
        "spread_pct": 0.0001,
    }
    algo.stats = None if change is None else m.VwapStats(**{**vars(algo.stats), **change})
    go(algo, enter)
    assert broker.orders == [], why


def test_gap_skips_what_it_cannot_or_must_not_trade(broker, monkeypatch):
    """No quote, below its lowest price, a stop that would sit below zero, or already held by someone."""
    m, algo, _ = gap(monkeypatch)
    monkeypatch.setattr(m, "now_ny", lambda: FAKE_NOW)
    algo.backend.http = broker.client()
    algo.backend._data_checked_at = float("-inf")
    quote = lambda s, bid, ask: {
        "symbol": s,
        "bid": bid,
        "ask": ask,
        "last": ask,
        "spread_pct": 0.0001,
    }
    broker.quotes |= {
        "PENNY": quote("PENNY", 3.99, 4.0), "WILD": quote("WILD", 9.99, 10.0), "HELD": quote("HELD", 49.99, 50.0),
        "GOOD": quote("GOOD", 49.99, 50.0),
    }  # fmt: skip
    algo.gappers = [
        m.GapCandidate("NOQUOTE", 0.09, 1.0), m.GapCandidate("PENNY", 0.08, 0.1), m.GapCandidate("WILD", 0.07, 12.0),
        m.GapCandidate("HELD", 0.06, 1.0), m.GapCandidate("GOOD", 0.05, 1.0),
    ]  # fmt: skip
    go(algo, lambda: algo._enter_gappers({"HELD"}))
    assert [o["symbol"] for o in broker.orders_of("limit")] == ["GOOD"] and list(algo.active) == [
        "GOOD"
    ]


def test_gap_waits_when_the_scanner_does_not_answer_and_counts_a_day_without_gappers(
    broker, monkeypatch
):
    _, algo, _ = gap(monkeypatch)
    algo.gappers, names = [], []
    marked = []

    async def universe():
        return names

    monkeypatch.setattr(algo, "_universe", universe)
    monkeypatch.setattr(algo, "_mark_entered", lambda: marked.append(1))
    algo.backend.http = broker.client()
    algo.backend._data_checked_at = float("-inf")
    go(algo, lambda: algo._enter_gappers(set()))
    assert marked == []  # nothing came back at all: ask again next cycle
    names.append("KO")
    algo.backend.http = broker.client()
    go(algo, lambda: algo._enter_gappers(set()))
    assert marked == [1]


def bar(minute, high=100.0, low=99.0, volume=1000, date="2026-07-02 09:{:02d}:00-04:00"):
    return {
        "date": date.format(minute),
        "open": 99.5,
        "high": high,
        "low": low,
        "close": 99.8,
        "volume": volume,
    }


@pytest.mark.parametrize(
    ("bars", "want"),
    [
        ([bar(i) for i in range(30, 45)], (100.0, 99.0)),
        (
            [bar(i) for i in range(30, 45)] + [bar(50, high=120.0)],
            (100.0, 99.0),
        ),  # 09:50 isn't in it
        ([bar(i) for i in range(30, 33)], None),  # too few to call a range
        ([bar(i, volume=0) for i in range(30, 45)], None),
        ([bar(i, date="no time") for i in range(30, 45)], None),
        ([bar(i, low=99.99) for i in range(30, 45)], "burnt"),  # too narrow a range: no trade today
        ([bar(i, low=80.0) for i in range(30, 45)], "burnt"),
    ],
)
def test_orbs_opening_range(broker, monkeypatch, bars, want):
    m, algo, _ = orb(monkeypatch)
    monkeypatch.setattr(m, "now_ny", lambda: FAKE_NOW)
    broker.history[SYMBOL] = bars
    algo.backend.http = broker.client()
    got = []

    async def build():
        got.append(await algo._build_range(SYMBOL))

    go(algo, build)
    if want is None:
        assert got == [None] and SYMBOL not in algo.traded_today
    elif want == "burnt":
        assert SYMBOL in algo.traded_today
    else:
        assert (got[0].high, got[0].low) == want and SYMBOL not in algo.traded_today


def test_orb_needs_volume_behind_the_breakout(broker, monkeypatch):
    m, algo, enter = orb(monkeypatch)
    monkeypatch.setattr(m, "now_ny", lambda: FAKE_NOW)
    broker.quotes[SYMBOL] = {
        "symbol": SYMBOL,
        "bid": 100.49,
        "ask": 100.5,
        "last": 100.5,
        "spread_pct": 0.0001,
    }
    for close, volume in ((100.5, 1000), (100.0, 9000)):
        broker.history[SYMBOL] = [
            {"date": str(FAKE_NOW - timedelta(minutes=1)), "open": 100, "high": 100.6, "low": 100, "close": close, "volume": volume}
        ]  # fmt: skip
        algo.backend.http = broker.client()
        algo.backend._data_checked_at = float("-inf")
        go(algo, enter)
        assert broker.orders == [] and SYMBOL not in algo.traded_today
