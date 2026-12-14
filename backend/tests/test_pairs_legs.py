"""pairs_stat_arb: a partial fill is trimmed back to equal dollars per leg."""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 30, 10, 30, tzinfo=NY)


def _algo(broker, monkeypatch):
    import pairs_stat_arb_algo as ps

    monkeypatch.setattr(ps, "now_ny", lambda: NOW)
    for sym, px in (("XLK", 107.8), ("QQQ", 108.9)):
        broker.quotes[sym] = {"symbol": sym, "bid": px - 0.01, "ask": px + 0.01, "last": px,
                              "spread_pct": 0.0002}  # fmt: skip
    algo = ps.PairsStatArbAlgo()
    algo.backend.http = broker.client()
    return ps, algo


def test_the_larger_leg_is_trimmed_to_the_smaller_ones_dollars(broker, monkeypatch):
    _ps, algo = _algo(broker, monkeypatch)

    async def run():
        # leg A filled 9 ($970), leg B only 3 ($327): A is trimmed to 3 shares
        got = await algo._balance_legs(("XLK", "BUY", 9, 107.8), ("QQQ", "SELL", 3, 108.9))
        await algo.backend.aclose()
        return got

    assert asyncio.run(run()) == (3, 3)
    (trim,) = broker.orders_of("limit", action="SELL")
    assert trim["symbol"] == "XLK" and trim["quantity"] == 6  # the entry was a BUY: sold back


def test_a_short_leg_that_is_too_big_is_bought_back(broker, monkeypatch):
    _ps, algo = _algo(broker, monkeypatch)

    async def run():
        got = await algo._balance_legs(("XLK", "BUY", 2, 107.8), ("QQQ", "SELL", 9, 108.9))
        await algo.backend.aclose()
        return got

    assert asyncio.run(run()) == (2, 2)
    (trim,) = broker.orders_of("limit", action="BUY")
    assert trim["symbol"] == "QQQ" and trim["quantity"] == 7


def test_legs_within_the_tolerance_are_left_alone(broker, monkeypatch):
    _ps, algo = _algo(broker, monkeypatch)

    async def run():
        got = await algo._balance_legs(("XLK", "BUY", 9, 107.8), ("QQQ", "SELL", 8, 108.9))
        await algo.backend.aclose()
        return got

    assert asyncio.run(run()) == (9, 8)  # $970 vs $871: within 15%
    assert not broker.orders


def test_entry_with_a_partial_leg_opens_the_pair_at_balanced_shares(broker, monkeypatch):
    ps, algo = _algo(broker, monkeypatch)
    algo.backend.market_data_live = lambda: _true()
    calls: list[tuple[str, str, int]] = []

    async def stats(a, b):
        return ps.SpreadStats(beta=1.0, z=-2.4, price_a=107.8, price_b=108.9)

    async def leg(symbol, action, shares, gate_spread):
        calls.append((symbol, action, shares))
        if gate_spread:  # the entry: leg A fills in full, leg B only 3 shares
            return shares if symbol == "XLK" else 3
        return shares  # the trim fills

    algo._spread_stats = stats
    algo._marketable_leg = leg

    async def run():
        await algo._try_enter("XLK", "QQQ")
        await algo.backend.aclose()

    asyncio.run(run())
    pair = algo.open_pairs[("XLK", "QQQ")]
    assert (pair.shares_a, pair.shares_b) == (3, 3)
    assert calls[-1] == ("XLK", "SELL", 6)  # leg A, bought 9, trimmed back to 3


async def _true():
    return True


def _entry_with_leg_b_missing(ps, algo, unwound):
    """Enter XLK/QQQ (long_a: BUY 9 XLK, SELL QQQ): leg A fills 9, leg B nothing, the unwind
    of leg A fills ``unwound`` shares."""
    algo.backend.market_data_live = lambda: _true()

    async def stats(a, b):
        return ps.SpreadStats(beta=1.0, z=-2.4, price_a=107.8, price_b=108.9)

    async def leg(symbol, action, shares, gate_spread):
        if gate_spread:
            return shares if symbol == "XLK" else 0
        return unwound

    algo._spread_stats = stats
    algo._marketable_leg = leg

    async def run():
        await algo._try_enter("XLK", "QQQ")
        await algo.backend.aclose()

    asyncio.run(run())


def test_a_leg_a_unwind_that_misses_is_kept_as_a_one_legged_pair(broker, monkeypatch):
    ps, algo = _algo(broker, monkeypatch)
    _entry_with_leg_b_missing(ps, algo, unwound=0)  # e.g. the unwind's quote failed
    pair = algo.open_pairs[("XLK", "QQQ")]
    assert (pair.direction, pair.shares_a, pair.shares_b) == ("long_a", 9, 0)
    assert algo._saved_entry_time(("XLK", "QQQ")) == NOW  # persisted: a restart keeps it


def test_a_partly_filled_unwind_keeps_the_rest(broker, monkeypatch):
    ps, algo = _algo(broker, monkeypatch)
    _entry_with_leg_b_missing(ps, algo, unwound=4)
    pair = algo.open_pairs[("XLK", "QQQ")]
    assert (pair.shares_a, pair.shares_b) == (5, 0)


def test_a_full_unwind_leaves_nothing_tracked(broker, monkeypatch):
    ps, algo = _algo(broker, monkeypatch)
    _entry_with_leg_b_missing(ps, algo, unwound=9)
    assert not algo.open_pairs


def test_closing_a_one_legged_pair_sends_only_the_held_leg(broker, monkeypatch):
    ps, algo = _algo(broker, monkeypatch)
    pair = ps.OpenPair("XLK", "QQQ", "long_a", 9, 0, NOW)
    algo.open_pairs[("XLK", "QQQ")] = pair
    broker.positions["XLK"] = {
        "symbol": "XLK",
        "position": 9,
        "avgCost": 107.8,
        "marketPrice": 107.8,
    }

    async def run():
        await algo._close_pair(pair, "one-legged")
        await algo.backend.aclose()

    asyncio.run(run())
    (sell,) = broker.orders_of("limit")
    assert (sell["symbol"], sell["action"], sell["quantity"]) == ("XLK", "SELL", 9)
    assert not algo.open_pairs
