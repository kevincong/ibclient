"""Break-even means after all costs (user rule 2026-11-25): both commissions,
the exit's half-spread and slippage, never the raw entry price."""

import asyncio

import pytest

from app.core.costs import breakeven_stop, commission, half_spread


def test_commission_is_ibkr_pro_fixed():
    assert commission(3) == 1.0 and commission(400) == 2.0
    assert commission(10, price=5.0) == 0.5  # capped at 1% of the trade's value


@pytest.mark.parametrize(
    ("entry", "side", "shares", "spread", "expected"),
    [
        (50.0, 1, 10, 0.0, 50.21),  # 2 x $1 / 10 = 0.20 + 2 bp = 0.01 -> up to the next cent
        (50.0, -1, 10, 0.0, 49.79),  # a short's break-even is below its entry
        (50.0, 1, 10, 0.05, 50.26),  # plus half the quoted spread
        (101.42, 1, 14, 0.0, 101.59),
        (0.5, 1, 1000, 0.0, 0.5101),  # 2 x $5 / 1000 = 0.01 + 2 bp; $0.0001 ticks
    ],
)
def test_breakeven_stop_covers_every_cost(entry, side, shares, spread, expected):
    stop = breakeven_stop(entry, side, shares, spread)
    assert stop == expected
    net = side * (stop - entry) * shares - 2 * commission(shares, entry) - spread * shares
    assert net >= -1e-9  # a stop-out there loses nothing after costs


def test_half_spread_needs_both_sides():
    assert half_spread({"bid": 10.0, "ask": 10.04}) == pytest.approx(0.02)
    assert half_spread({"bid": 10.0}) == 0.0 and half_spread(None) == 0.0
    assert half_spread({"bid": 10.0, "ask": 9.99}) == 0.0  # crossed: no spread to pay


def test_orb_waits_until_the_price_clears_the_costs(broker, monkeypatch):
    """At +1R with R smaller than the costs, the stop stays where it is."""
    import opening_range_breakout_algo as orb

    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()
    pos = orb.ActivePosition("TSLA", 1, 100.0, 99.9, None, last_market_price=100.1)
    pos.hard_stop_id = 5

    async def run():
        await algo._ratchet_to_breakeven(pos, 1.0)  # break-even 102.03 > 100.10
        await algo.backend.aclose()

    asyncio.run(run())
    assert not pos.breakeven_moved and pos.hard_stop_id == 5 and not broker.cancelled
