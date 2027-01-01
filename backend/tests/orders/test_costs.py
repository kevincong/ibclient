"""Break-even means after all costs (user rule 2026-11-25): both commissions,
the exit's half-spread and slippage, never the raw entry price."""

import asyncio

import pytest

from app.core.orders.costs import breakeven_stop, commission, half_spread, order_cost


def test_commission_is_ibkr_pro_fixed():
    assert commission(3) == 1.0 and commission(400) == 2.0
    assert commission(10, price=5.0) == 0.5  # capped at 1% of the trade's value


def test_tiered_commission_plus_pass_through_fees():
    # 30 shares at $100 taking liquidity: $0.35 minimum + (0.0002 clearing + 0.003 venue) x 30
    assert commission(30, 100.0, plan="tiered") == pytest.approx(0.35 + 0.0032 * 30)
    # adding liquidity earns the venue rebate (conservative $0.0015)
    assert commission(30, 100.0, plan="tiered", liquidity="add") == pytest.approx(
        0.35 - 0.0013 * 30
    )
    # a large marketable order costs more than on fixed: $3.50 + $3.20 vs $5
    assert commission(1000, 100.0, plan="tiered") == pytest.approx(6.7)
    assert commission(1000, 100.0, plan="fixed") == pytest.approx(5.0)
    # the 1% cap applies to the commission; fees come on top
    assert commission(10, 2.0, plan="tiered") == pytest.approx(0.2 + 0.032)
    # a rebate never makes an order pay us
    assert commission(10_000, 0.5, plan="tiered", liquidity="add") >= 0.0


def test_the_plan_comes_from_ib_pricing(monkeypatch):
    from app.core.orders import costs

    monkeypatch.setenv("IB_PRICING", "Tiered")
    assert costs._plan() == "tiered"
    monkeypatch.setenv("IB_PRICING", "flat")
    with pytest.raises(ValueError):
        costs._plan()


def test_breakeven_follows_the_accounts_plan(monkeypatch):
    from app.core.orders import costs

    fixed = breakeven_stop(50.0, 1, 10)  # 2 x $1 / 10 shares = 0.20 of costs
    monkeypatch.setattr(costs, "PLAN", "tiered")
    tiered = breakeven_stop(50.0, 1, 10)  # 2 x ($0.35 + $0.032) / 10 = 0.08 (+ 2 bp, SEC fee)
    assert tiered < fixed and tiered == 50.09


@pytest.mark.parametrize(
    ("entry", "side", "shares", "spread", "expected"),
    [
        (50.0, 1, 10, 0.0, 50.22),  # 2 x $1 / 10 = 0.20 + 2 bp = 0.01 + SEC fee 0.001 -> next cent
        (50.0, -1, 10, 0.0, 49.78),  # a short's break-even is below its entry
        (50.0, 1, 10, 0.05, 50.27),  # plus half the quoted spread
        (101.42, 1, 14, 0.0, 101.59),
        (0.5, 1, 1000, 0.0, 0.5102),  # 2 x $5 / 1000 = 0.01 + 2 bp; $0.0001 ticks
    ],
)
def test_breakeven_stop_covers_every_cost(entry, side, shares, spread, expected):
    stop = breakeven_stop(entry, side, shares, spread)
    assert stop == expected
    sec = 20.6e-6 * shares * entry
    net = side * (stop - entry) * shares - 2 * commission(shares, entry) - spread * shares - sec
    assert net >= -1e-9  # a stop-out there loses nothing after costs


def test_order_cost_prices_one_order_from_its_fills():
    # fixed: the minimum and the cap apply to the whole order, plus the SEC fee on a sale
    parts = [
        {"shares": 10, "price": 50.0, "side": "SLD"},
        {"shares": 10, "price": 50.0, "side": "SLD"},
    ]
    assert order_cost(parts, "fixed") == pytest.approx(1.0 + 20.6e-6 * 1000)
    # tiered: $0.0035 x 200 = $0.70 + clearing $0.04; 100 shares take (+$0.30), 100 add (-$0.15)
    mixed = [
        {"shares": 100, "price": 20.0, "side": "BOT", "liquidity": "remove"},
        {"shares": 100, "price": 20.0, "side": "BOT", "liquidity": "add"},
    ]
    assert order_cost(mixed, "tiered") == pytest.approx(0.70 + 0.04 + 0.30 - 0.15)
    # routed and unknown liquidity count as taking, like commission()'s default
    routed = [{"shares": 200, "price": 20.0, "side": "BOT", "liquidity": "routed"}]
    assert order_cost(routed, "tiered") == pytest.approx(commission(200, 20.0, plan="tiered"))
    assert order_cost([{"shares": 200, "price": 20.0}], "tiered") == order_cost(routed, "tiered")
    # a rebate never takes an order below zero (1% cap: $0.50 + $3.20 fees - $4.50 back)
    tiny = [{"shares": 1000, "price": 0.05, "side": "BOT", "liquidity": "add"}]
    assert order_cost(tiny, "tiered") == 0.0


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
