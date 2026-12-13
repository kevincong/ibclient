"""pairs_stat_arb: a restart keeps an adopted pair's entry time (its 15-day time stop)."""

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
ENTERED = datetime(2026, 11, 16, 15, 40, tzinfo=NY)
NOW = datetime(2026, 12, 1, 10, 30, tzinfo=NY)  # 14 days 19 h after the entry


def _book(broker, algo, sym_a="XLK", sym_b="QQQ"):
    broker.positions.clear()
    broker.positions[sym_a] = {
        "symbol": sym_a,
        "position": -10,
        "avgCost": 100.0,
        "marketPrice": 100.0,
    }
    broker.positions[sym_b] = {
        "symbol": sym_b,
        "position": 10,
        "avgCost": 100.0,
        "marketPrice": 100.0,
    }
    algo.backend.ledger.add(sym_a, -10)
    algo.backend.ledger.add(sym_b, 10)


def _algo(broker, monkeypatch, now):
    import pairs_stat_arb_algo as ps

    monkeypatch.setattr(ps, "now_ny", lambda: now)
    monkeypatch.setattr(ps, "PAIRS", [("XLK", "QQQ")])
    algo = ps.PairsStatArbAlgo()
    algo.backend.http = broker.client()
    return ps, algo


def test_a_restart_keeps_the_pairs_entry_time(broker, monkeypatch):
    ps, first = _algo(broker, monkeypatch, ENTERED)
    first.open_pairs[("XLK", "QQQ")] = ps.OpenPair("XLK", "QQQ", "short_a", 10, 10, ENTERED)
    first._persist_entries()

    _, second = _algo(broker, monkeypatch, NOW)  # a fresh process two weeks later
    _book(broker, second)

    async def run():
        await second._reconcile()
        await second.backend.aclose()

    asyncio.run(run())
    pair = second.open_pairs[("XLK", "QQQ")]
    assert pair.entry_time == ENTERED  # not the restart time
    assert NOW - pair.entry_time >= timedelta(
        days=ps.MAX_HOLD_DAYS - 1
    )  # one day short of its time stop


def test_an_unknown_entry_time_starts_the_clock_at_adoption_and_is_then_saved(broker, monkeypatch):
    _ps, algo = _algo(broker, monkeypatch, NOW)
    _book(broker, algo)

    async def run():
        await algo._reconcile()
        await algo.backend.aclose()

    asyncio.run(run())
    assert algo.open_pairs[("XLK", "QQQ")].entry_time == NOW
    assert algo._saved_entry_time(("XLK", "QQQ")) == NOW  # a later restart remembers it


def test_a_closed_pair_is_forgotten(broker, monkeypatch):
    ps, algo = _algo(broker, monkeypatch, NOW)
    algo.open_pairs[("XLK", "QQQ")] = ps.OpenPair("XLK", "QQQ", "short_a", 10, 10, ENTERED)
    algo._persist_entries()
    assert algo._saved_entry_time(("XLK", "QQQ")) == ENTERED
    algo.open_pairs.clear()
    algo._persist_entries()
    assert algo._saved_entry_time(("XLK", "QQQ")) is None


def test_a_single_owned_leg_is_adopted_one_legged_and_flatten_closes_it(broker, monkeypatch):
    ps, algo = _algo(broker, monkeypatch, NOW)
    broker.positions.clear()
    broker.positions["XLK"] = {
        "symbol": "XLK",
        "position": -10,
        "avgCost": 100.0,
        "marketPrice": 100.0,
    }
    broker.quotes["XLK"] = {
        "symbol": "XLK",
        "bid": 99.99,
        "ask": 100.01,
        "last": 100.0,
        "spread_pct": 0.0002,
    }
    algo.backend.ledger.add("XLK", -10)
    monkeypatch.setattr(ps, "RES_ENABLED", False)

    async def run():
        await algo._reconcile()
        p = algo.open_pairs[("XLK", "QQQ")]
        adopted = (p.direction, p.shares_a, p.shares_b)  # flatten then closes it to 0
        await algo.flatten_owned()
        await algo.backend.aclose()
        return adopted

    adopted = asyncio.run(run())
    assert adopted == ("short_a", 10, 0)
    assert not algo.open_pairs
    (buy,) = broker.orders_of("limit")
    assert (buy["symbol"], buy["action"], buy["quantity"]) == ("XLK", "BUY", 10)


def test_a_single_leg_b_is_adopted_with_the_matching_direction(broker, monkeypatch):
    _ps, algo = _algo(broker, monkeypatch, NOW)
    broker.positions.clear()
    broker.positions["QQQ"] = {
        "symbol": "QQQ",
        "position": -7,
        "avgCost": 100.0,
        "marketPrice": 100.0,
    }
    algo.backend.ledger.add("QQQ", -7)

    async def run():
        await algo._reconcile()
        await algo.backend.aclose()

    asyncio.run(run())
    pair = algo.open_pairs[("XLK", "QQQ")]
    assert (pair.direction, pair.shares_a, pair.shares_b) == (
        "long_a",
        0,
        7,
    )  # long_a holds B short
