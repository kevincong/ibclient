"""pairs_stat_arb: every way out of a pair, and what the stock book does when data are missing. It holds for
weeks without a broker stop: the dollar stop, the z stop and the time stop are its only protection."""

import asyncio
from datetime import datetime, timedelta

import pairs_stat_arb_algo as ps
import pytest

from app.core.market_calendar import NY

NOW = datetime(2026, 12, 23, 11, 0, tzinfo=NY)
PAIR = ("EWA", "EWC")


@pytest.fixture
def desk(broker, monkeypatch):
    """A pair short 20 EWA / long 20 EWC, opened a day ago; ``z`` is what the spread reads now."""
    said: list[str] = []
    monkeypatch.setattr(ps, "log", said.append)
    monkeypatch.setattr(ps, "now_ny", lambda: NOW)
    monkeypatch.setattr(ps, "PAIRS", [PAIR])
    monkeypatch.setattr(ps, "RES_ENABLED", False)
    algo = ps.PairsStatArbAlgo()
    algo.backend.http = broker.client()
    algo.said, algo.z = said, 1.5

    async def stats(a, b):
        return (
            None
            if algo.z is None
            else ps.SpreadStats(beta=1.0, z=algo.z, price_a=50.0, price_b=50.0)
        )

    monkeypatch.setattr(algo, "_spread_stats", stats)
    hold(broker, algo, {"EWA": -20, "EWC": 20})
    algo.open_pairs[PAIR] = ps.OpenPair(*PAIR, "short_a", 20, 20, NOW - timedelta(days=1))
    return algo


def hold(broker, algo, shares, pnl=0.0):
    for symbol, n in shares.items():
        broker.positions[symbol] = {
            "symbol": symbol, "position": n, "avgCost": 50.0, "marketPrice": 50.0, "unrealizedPNL": pnl,
        }  # fmt: skip
        broker.quotes[symbol] = {"symbol": symbol, "bid": 49.99, "ask": 50.01, "last": 50.0, "spread_pct": 0.0004}  # fmt: skip
        algo.backend.ledger.add(symbol, n - algo.backend.ledger.shares(symbol))


def cycle(broker, algo, step=None):
    algo.backend.http = broker.client()

    async def run():
        await (step or algo._cycle)()
        await algo.backend.aclose()

    asyncio.run(run())
    return [(o["symbol"], o["action"], o["quantity"]) for o in broker.orders_of("limit")]


BOTH = [("EWA", "BUY", 20), ("EWC", "SELL", 20)]


@pytest.mark.parametrize(
    ("z", "pnl", "days", "why"),
    [
        (0.4, 0.0, 1, "converged (z=+0.40)"),
        (-3.6, 0.0, 1, "z-stop (z=-3.60)"),
        (1.5, ps.PAIR_STOP_DOLLARS / 2 - 0.01, 1, "dollar-stop"),
        (1.5, 0.0, ps.MAX_HOLD_DAYS, "time-stop"),
        (None, 0.0, ps.MAX_HOLD_DAYS, "time-stop"),  # without data the clock still counts
    ],
)
def test_a_pair_closes_both_legs(broker, desk, z, pnl, days, why):
    desk.z = z
    hold(broker, desk, {"EWA": -20, "EWC": 20}, pnl)
    desk.open_pairs[PAIR].entry_time = NOW - timedelta(days=days)
    assert cycle(broker, desk) == BOTH and desk.open_pairs == {}
    assert any(f"pair closed ({why}" in line for line in desk.said)
    assert desk._in_cooldown(PAIR)  # not straight back in


@pytest.mark.parametrize(
    ("z", "pnl", "days"),
    [(3.4, 0.0, 1), (0.6, 0.0, 1), (1.5, ps.PAIR_STOP_DOLLARS / 2 + 0.01, 1), (1.5, 0.0, ps.MAX_HOLD_DAYS - 1)],
)  # fmt: skip
def test_a_pair_just_inside_every_limit_stays(broker, desk, z, pnl, days):
    desk.z = z
    hold(broker, desk, {"EWA": -20, "EWC": 20}, pnl)
    desk.open_pairs[PAIR].entry_time = NOW - timedelta(days=days)
    assert cycle(broker, desk) == [] and PAIR in desk.open_pairs


@pytest.mark.parametrize("missing", ["unrealizedPNL", "cost too"])
def test_the_dollar_stop_works_out_the_loss_itself(broker, desk, missing):
    """TWS can send a position without its P&L; without the cost either there is nothing to judge by."""
    loss = -ps.PAIR_STOP_DOLLARS / 20 + 0.1
    for symbol in PAIR:
        del broker.positions[symbol]["unrealizedPNL"]
    broker.positions["EWA"]["marketPrice"] = 50.0 + loss  # short 20: this much against it
    if missing == "cost too":
        broker.positions["EWA"]["avgCost"] = None
    assert cycle(broker, desk) == (BOTH if missing == "unrealizedPNL" else [])


def test_a_leg_closed_by_hand_takes_the_other_with_it(broker, desk):
    del broker.positions["EWA"]
    assert cycle(broker, desk) == [("EWC", "SELL", 20)]
    assert desk.open_pairs == {} and any("one-legged" in line for line in desk.said)


def test_a_pair_closed_by_hand_is_forgotten(broker, desk):
    broker.positions.clear()
    assert cycle(broker, desk) == []
    assert desk.open_pairs == {} and desk._in_cooldown(PAIR)


def test_a_leg_that_does_not_fill_is_sold_next_time(broker, desk):
    desk.z, quote = 0.0, broker.quotes.pop("EWC")
    assert cycle(broker, desk) == [("EWA", "BUY", 20)]
    assert (desk.open_pairs[PAIR].shares_a, desk.open_pairs[PAIR].shares_b) == (0, 20)
    broker.quotes["EWC"] = quote
    assert cycle(broker, desk) == BOTH and desk.open_pairs == {}


def test_nothing_is_done_on_an_unread_account_or_outside_the_session(broker, desk, monkeypatch):
    desk.z = 0.0
    broker.positions_fail = True
    assert cycle(broker, desk) == [] and PAIR in desk.open_pairs
    broker.positions_fail = False
    monkeypatch.setattr(ps, "now_ny", lambda: NOW.replace(hour=16, minute=30))
    assert cycle(broker, desk) == [] and PAIR in desk.open_pairs


# ---- the stock book


@pytest.fixture
def book(broker, desk, monkeypatch):
    monkeypatch.setattr(ps, "RES_ENABLED", True)
    monkeypatch.setattr(ps, "RES_UNIVERSE", {"BAC": "XLF", "GS": "XLF"})
    monkeypatch.setattr(ps, "PAIRS", [])
    monkeypatch.setattr(ps, "now_ny", lambda: NOW.replace(hour=15, minute=51))
    desk.open_pairs.clear()
    broker.positions.clear()
    hold(broker, desk, {"BAC": 40})
    for symbol in ("GS", "XLF"):
        broker.quotes[symbol] = {"symbol": symbol, "bid": 49.99, "ask": 50.01, "last": 50.0}
    day = NOW.date() - timedelta(days=100)
    bars = [{"date": str(day + timedelta(days=i)), "close": 50.0 + i % 3 / 10} for i in range(100)]
    broker.history |= {"BAC": bars, "GS": bars, "XLF": bars}
    return desk


@pytest.mark.parametrize("what", ["delayed data", "unread positions", "no closes"])
def test_the_book_decides_later_when_it_cannot_see(broker, book, what):
    """Not decided for the day: the next cycle in the window asks again."""
    if what == "delayed data":
        broker.data_live = False
    elif what == "unread positions":
        broker.positions_fail = True
    else:
        broker.history.clear()
    assert cycle(broker, book, book._res_decide) == [] and book.res_decided_day is None
    broker.data_live, broker.positions_fail = True, False
    book.backend._data_checked_at = float("-inf")  # the answer is kept for some seconds
    if what != "no closes":
        cycle(broker, book, book._res_decide)
        assert book.res_decided_day == str(NOW.date())


@pytest.mark.parametrize("without", ["BAC", "XLF"])
def test_no_hedge_is_sized_from_a_missing_price(broker, book, without):
    book.res_betas = {"BAC": 1.0}
    del broker.quotes[without]
    prices = {"BAC": None, "XLF": None}
    assert cycle(broker, book, lambda: book._res_hedge(prices, {"BAC": 40}, {})) == []
    assert any(line.startswith("[XLF] hedge skipped: no price") for line in book.said)


@pytest.mark.parametrize(("held", "orders"), [(0, [("XLF", "SELL", 40)]), (-39, []), (-30, [("XLF", "SELL", 10)]), (-52, [("XLF", "BUY", 12)])])  # fmt: skip
def test_the_hedge_follows_the_stocks_but_not_every_share(broker, book, held, orders):
    prices = {"BAC": 50.0, "XLF": 50.0}
    owned = {"XLF": {"position": held}} if held else {}
    assert cycle(broker, book, lambda: book._res_hedge(prices, {"BAC": 40}, owned)) == orders


def test_a_fault_in_the_book_leaves_the_pairs_running(broker, book, monkeypatch):
    monkeypatch.setattr(ps, "PAIRS", [PAIR])
    monkeypatch.setattr(ps, "now_ny", lambda: NOW)
    tried = []

    async def broken():
        raise RuntimeError("a surprise")

    async def enter(a, b):
        tried.append((a, b))
        raise RuntimeError("another")

    monkeypatch.setattr(book, "_res_decide", broken)
    monkeypatch.setattr(book, "_try_enter", enter)
    cycle(broker, book)
    assert tried == [PAIR]
    assert book.said == ["residual book error: a surprise", "[EWA/EWC] entry check error: another"]


@pytest.mark.parametrize(
    ("at", "decided", "seconds"),
    [("11:00", False, ps.CYCLE_SECONDS), ("15:49", False, 60.0), ("15:49", True, ps.CYCLE_SECONDS), ("15:51", False, 5.0)],
)  # fmt: skip
def test_it_wakes_up_for_the_decision(book, monkeypatch, at, decided, seconds):
    now = NOW.replace(hour=int(at[:2]), minute=int(at[3:]))
    monkeypatch.setattr(ps, "now_ny", lambda: now)
    book.res_decided_day = str(now.date()) if decided else None
    assert book._sleep_seconds() == seconds
