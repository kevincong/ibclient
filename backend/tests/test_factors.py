"""Fama-French factor regression of daily strategy returns (backtest/factors.py, `daily --factors`)."""

import math
import random
from datetime import date, timedelta

from backtest import columnar, factors

DAYS = [date(2020, 1, 1) + timedelta(days=i) for i in range(800)]


def table(days=DAYS, seed=7):
    rnd = random.Random(seed)
    return {d: {**{f: rnd.gauss(0, 0.01) for f in factors.FACTORS}, "rf": 0.0001} for d in days}


def strategy(tab, alpha=0.0004, noise=0.002, seed=3):
    rnd = random.Random(seed)
    betas = {"mkt_rf": 0.8, "smb": 0.3, "hml": 0.0, "rmw": 0.0, "cma": 0.0, "mom": -0.2}
    return [
        tab[d]["rf"] + alpha + sum(b * tab[d][f] for f, b in betas.items()) + rnd.gauss(0, noise)
        for d in DAYS
    ]


def test_recovers_alpha_and_betas_with_a_newey_west_t():
    tab = table()
    res = factors.regress(DAYS, strategy(tab), tab)
    assert res["n"] == 800 and res["coverage"] == 1.0
    assert abs(res["mkt_rf"] - 0.8) < 0.03 and abs(res["smb"] - 0.3) < 0.03
    assert abs(res["mom"] + 0.2) < 0.03 and abs(res["hml"]) < 0.03
    assert abs(res["alpha_per_year"] - 0.0004 * 252) < 0.03  # 10.1% a year, noise 0.2% a day
    assert res["t_alpha"] > 3 and res["r2"] > 0.95
    # no alpha: t near 0, the exposures still found
    flat = factors.regress(DAYS, strategy(tab, alpha=0.0), tab)
    assert abs(flat["t_alpha"]) < 2.5 and abs(flat["mkt_rf"] - 0.8) < 0.03


def test_the_excess_return_is_over_the_factor_files_rf():
    tab = {d: {**v, "rf": 0.0002} for d, v in table().items()}
    rets = [tab[d]["rf"] + 0.5 * tab[d]["mkt_rf"] + 1e-5 * math.sin(i) for i, d in enumerate(DAYS)]
    res = factors.regress(DAYS, rets, tab)
    assert abs(res["alpha"]) < 1e-5  # rf earned is not alpha


def test_only_days_with_factors_count_and_coverage_says_so():
    tab = table(DAYS[:600])  # the library ends before the backtest does
    res = factors.regress(DAYS, strategy(table()), tab)
    assert res["n"] == 600 and res["coverage"] == 0.75
    assert (
        res["last_factor_day"] == DAYS[599].isoformat() and res["last_day"] == DAYS[599].isoformat()
    )
    part = factors.regress(DAYS, strategy(table()), tab, start=DAYS[500], end=DAYS[700])
    assert part["n"] == 100 and abs(part["coverage"] - 100 / 201) < 1e-12
    few = factors.regress(DAYS, strategy(table()), tab, start=DAYS[595])
    assert "alpha" not in few and few["n"] == 5
    assert "too few days" in factors.describe("dual_momentum", few)


def test_load_reads_percent_as_fractions(tmp_path):
    path = str(tmp_path / "factors_daily.csv")
    cols = ["date", *factors.FACTORS, "rf"]
    columnar.write_rows(path, cols, [{"date": "2026-09-30", "mkt_rf": "-0.26", "smb": "0.1", "hml": "-0.88",
                                      "rmw": "-0.35", "cma": "0.19", "mom": "0.32", "rf": "0.01"}])  # fmt: skip
    tab = factors.load(path)
    want = {"mkt_rf": -0.0026, "smb": 0.001, "hml": -0.0088, "rmw": -0.0035, "cma": 0.0019, "mom": 0.0032,
            "rf": 0.0001}  # fmt: skip
    assert list(tab) == [date(2026, 9, 30)]
    assert all(abs(tab[date(2026, 9, 30)][k] - v) < 1e-15 for k, v in want.items())


def test_describe_line():
    tab = table()
    line = factors.describe("hold:SPY", factors.regress(DAYS, strategy(tab), tab))
    assert line.startswith("  hold:SPY") and "alpha/y +" in line and "mkt_rf +0.8" in line
    assert "800 days (100% of the period)" in line


def test_newey_west_shrinks_the_t_when_residuals_are_autocorrelated():
    """A strategy that holds for weeks has autocorrelated daily residuals: the plain (lag-0) t
    overstates the evidence. AR(1) residuals with phi 0.8 make the NW t clearly smaller."""
    tab, rnd, e, rets = table(), random.Random(11), 0.0, []
    for d in DAYS:
        e = 0.8 * e + rnd.gauss(0, 0.002)
        rets.append(tab[d]["rf"] + 0.0003 + 0.5 * tab[d]["mkt_rf"] + e)
    plain = factors.regress(DAYS, rets, tab, lags=0)
    nw = factors.regress(DAYS, rets, tab)
    assert nw["alpha"] == plain["alpha"]  # same estimate, only its error differs
    assert abs(nw["t_alpha"]) < 0.7 * abs(plain["t_alpha"])
