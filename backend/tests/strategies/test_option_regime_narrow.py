"""option_regime since R118: which structure it trades, and the narrowing that finds the widest spread in the budget."""

import option_regime_algo as ora
import pytest

from app.core.market import option_strategies as strategies
from tests.strategies.test_option_regime import desk, run  # noqa: F401 - desk is the fixture

# ruff: noqa: F811 - and the tests below take it as an argument


def leg(action, strike, delta, right="C"):
    return {"action": action, "right": right, "strike": float(strike), "expiry": "20270115", "ratio": 1, "delta": delta}  # fmt: skip


def narrow(desk, legs, budget, risk_of, listed=range(600, 801), unpriced=()):
    """What ``_narrow`` settles on and the widths it priced; ``risk_of(width)`` = one unit's max loss."""
    algo, asked = desk.make_algo(), []

    async def option_chain(symbol, expiry=None):
        return {"strikes": [float(k) for k in listed]}, None

    async def option_price_legs(symbol, narrower, quantity):
        width = max(abs(a["strike"] - b["strike"]) for a, b in zip(narrower[::2], narrower[1::2], strict=True))  # fmt: skip
        asked.append(width)
        if width in unpriced:
            return None, "no quotes"
        return {"legs": narrower, "risk": {"max_loss": risk_of(width)}}, None

    algo.backend.option_chain = option_chain
    algo.backend.option_price_legs = option_price_legs
    fitted = run(algo._narrow("SPY", {"strategy": "x", "legs": legs}, budget))
    return fitted, asked


SPY = [leg("BUY", 735, 0.60), leg("SELL", 757, 0.30)]  # 22 apart, as SPY's are at 740 and 15% vol


@pytest.mark.parametrize("fits", [1, 2, 3, 4, 7, 13, 21])
def test_the_widest_width_in_the_budget_is_found_in_a_few_prices(desk, fits):
    """Six evenly spaced tries were 22 (or 21), 17, 13, 9, 5 and 1 wide: a budget for 3 got the 1."""
    fitted, asked = narrow(desk, SPY, 100.0 * fits + 50, lambda w: 100.0 * w)
    assert [x["strike"] for x in fitted["legs"]] == [735.0, 735.0 + fits]
    assert len(asked) <= ora.NARROW_TRIES


def test_a_width_without_quotes_only_rules_itself_out(desk):
    fitted, asked = narrow(desk, SPY, 350.0, lambda w: 100.0 * w, unpriced={2.0, 6.0})
    assert fitted["risk"]["max_loss"] == 300.0 and len(asked) <= ora.NARROW_TRIES


def test_a_condors_wings_shrink_together(desk):
    legs = [
        leg("SELL", 700, -0.2, "P"),
        leg("BUY", 680, -0.08, "P"),
        leg("SELL", 770, 0.2),
        leg("BUY", 785, 0.08),
    ]
    fitted, _ = narrow(desk, legs, 420.0, lambda w: 80.0 * w)
    assert [x["strike"] for x in fitted["legs"]] == [700.0, 695.0, 770.0, 775.0]


def test_as_shipped_it_buys_call_spreads_in_every_uptrend_and_nothing_else():
    assert {"bull_call_spread"} == ora.ALLOWED
    for trend, by_vol in strategies.PLAYBOOK.items():
        for vol, names in by_vol.items():
            traded = [s for s in names if s in ora.ALLOWED]
            assert traded == (["bull_call_spread"] if "uptrend" in trend else []), (trend, vol)


def test_a_downtrend_is_left_alone(desk, monkeypatch):
    monkeypatch.setattr(ora, "ALLOWED", {"bull_call_spread"})
    desk.regime["XYZ"] = "bearish"
    algo = desk.make_algo()
    run(algo._cycle())
    assert algo.book.trades == [] and desk.all_trades == []


def test_an_uptrend_with_rich_premium_buys_the_call_spread(desk, monkeypatch):
    monkeypatch.setattr(ora, "ALLOWED", {"bull_call_spread"})
    algo = desk.make_algo()
    run(algo._cycle())
    (trade,) = algo.book.trades
    assert trade.strategy == "bull_call_spread" and trade.order_limit > 0  # a debit
    assert trade.max_loss * trade.quantity <= ora.RISK_PER_TRADE
