"""research/judges/option_regime_judge.py (R117, R118): its prices, its payoffs, a fair bet comes out at zero, and the
algo runs what the judge passed."""

import math
import sys
from pathlib import Path

import pytest

pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "research" / "judges"))
import option_regime_judge as judge

from app.core.market import option_math as om


def pricer(**x):
    return judge.Pricer("SPY", {"smile": 0.0, "q": 0.0} | x).set(740.0, 0.18, 1.0, 1.0, 0.04)


def test_without_a_smile_its_prices_are_black_scholes():
    p = pricer()
    assert p.level == pytest.approx(1.0, abs=0.002)  # no smile: the index is the at-the-money vol
    for right, strike in (("C", 750.0), ("P", 700.0)):
        mid, half, delta = p.quote(strike, right, 45)
        vol = p.atm(45)
        assert mid == pytest.approx(
            om.bs_price(740.0, strike, 45 / 365, vol, right, 0.04), rel=1e-6
        )
        assert delta == pytest.approx(
            om.bs_delta(740.0, strike, 45 / 365, vol, right, 0.04), abs=1e-6
        )
        assert half == pytest.approx(max(0.01, judge.HALF_SPREAD["SPY"] * mid))


def test_the_smile_makes_puts_dearer_than_calls_and_the_index_sits_above_the_money():
    p = judge.Pricer("SPY", {}).set(740.0, 0.18, 1.0, 1.0, 0.04)
    flat = judge.Pricer("SPY", {"smile": 0.0}).set(740.0, p.atm(30), 1.0, 1.0, 0.04)
    assert p.atm(30) < 0.18
    assert p.quote(690.0, "P", 30)[0] > flat.quote(690.0, "P", 30)[0]
    assert p.quote(780.0, "C", 30)[0] < flat.quote(780.0, "C", 30)[0]


def test_payoffs_of_a_debit_a_credit_and_a_condor():
    assert judge.risk([(1, "C", 735.0), (-1, "C", 738.0)], 1.8) == {"max_loss": pytest.approx(180), "max_profit": pytest.approx(120)}  # fmt: skip
    assert judge.risk([(-1, "P", 700.0), (1, "P", 696.0)], -1.0) == {"max_loss": pytest.approx(300), "max_profit": pytest.approx(100)}  # fmt: skip
    condor = [(-1, "P", 700.0), (1, "P", 695.0), (-1, "C", 770.0), (1, "C", 775.0)]
    assert judge.risk(condor, -1.5) == {
        "max_loss": pytest.approx(350),
        "max_profit": pytest.approx(150),
    }
    assert judge.risk([(1, "C", 735.0)], 9.0)["max_profit"] is None


def test_the_shipped_narrowing_steps_over_the_width_that_fits_and_the_fix_finds_it():
    p = judge.Pricer("SPY", {}).set(740.0, 0.15, 1.0, 1.0, 0.04)
    widths = {}
    for name, v in (("shipped", judge.SHIPPED), ("fit", judge.FIT)):
        legs, q = judge.build(p, "bull_put_spread", 35, 300.0, v)
        widths[name] = abs(legs[0][2] - legs[1][2])
        assert q["max_loss"] <= 300.0
    assert widths["fit"] > widths["shipped"] == 1.0


def test_a_fair_bet_comes_out_at_zero():
    assert judge.dry(3000)


def test_the_algo_runs_what_the_judge_passed():
    import option_regime_algo as ora

    calls = judge.CANDIDATES["CALLS"]
    assert set(calls["only"].values()) == ora.ALLOWED
    assert {
        "credit": judge.MIN_REWARD_RISK["credit"],
        "debit": calls["rr_debit"],
    } == ora.MIN_REWARD_RISK
    assert (calls["target"], calls["stop"]) == (ora.PROFIT_TARGET, ora.STOP_FRACTION)
    for name in ("MAX_CONTRACTS", "MAX_CROSSING_COST", "FEE_PER_CONTRACT", "MAX_FEE_SHARE", "LONG_PREMIUM_TARGET", "ADVERSE"):  # fmt: skip
        assert getattr(ora, name) == getattr(judge, name), name
    assert math.isclose(judge.FEE, ora.FEE_PER_CONTRACT, abs_tol=0.1)
