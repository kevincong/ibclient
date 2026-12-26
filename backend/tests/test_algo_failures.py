"""Every intraday algo through made-up trading days on which one request in twenty gets no answer, often a few
in a row, and the algo is stopped and started again twice (``sim.fail``, ``sim.restarts``).

Whatever fails, at the end of the day nothing may be left behind: no shares nobody looks after, no order
working on nothing, never the wrong side, never more than one entry's worth. Until #526 / #527 (2026-12-23)
a failed look at the account was taken for "nothing held" and a restart ignored the stop already working:
on days like these VWAP reversion, gap continuation and ORB were left with forgotten positions.

It says nothing about profit (made-up prices), and the troubles are far denser than in reality."""

from datetime import date, time

import pytest
from backtest import fetch, runner
from backtest.data import DataStore

from tests.test_algo_replay import INTRADAY, NAMES

DAY = date(2026, 11, 10)
SEEDS = (4, 24)  # before #526 / #527 gap, ORB, SOXL/SOXS and VWAP failed on these days
# Settings that make an algo trade on these prices, and the most one position may cost.
SETTINGS = {
    "gap_continuation": ({"MIN_GAP_PCT": 0.0005}, 1500),
    "orb": ({}, 1500),
    "order_flow_imbalance": ({}, 5000),
    "soxl_soxs": (
        {
            "RULE": "momentum",
            "STOP_LOSS_PCT": 0.03,
            "ENTER_ROC_THRESHOLD": 0.002,
            "EXIT_ROC_THRESHOLD": 0.0005,
            "MIN_HOLD_MINUTES": 5,
            "DISASTER_STOP_PCT": 0.06,
        },
        1000,
    ),
    "top_trade_rate": ({}, 1500),
    "vwap_reversion": ({"NOISE_DAYS": 1}, 5000),
}
SHORTS = ("gap_continuation", "top_trade_rate", "vwap_reversion")


@pytest.fixture(scope="module", params=SEEDS)
def day(request, tmp_path_factory):
    store = DataStore(str(tmp_path_factory.mktemp("failures") / "gen"))
    fetch.generate(store, NAMES, 2, DAY, seed=request.param, say=lambda _: None)
    return request.param, store


@pytest.mark.parametrize("algo", INTRADAY)
def test_nothing_is_left_behind_whatever_fails(day, algo):
    seed, store = day
    constants, most = SETTINGS[algo]
    (label, start, end) = runner.windows(store, DAY, DAY, (time(9, 25), time(16, 5)), False)[0]
    trouble = {"sim.seed": seed, "sim.fail": 0.05, "sim.restarts": 2}
    task = {"algo": algo, "data_dir": store.root, "label": label, "start": start, "end": end}
    r = runner.run_window(task | {"overrides": constants | trouble})
    assert r["error"] is None, r["error"]
    assert r["starts"] == 3 and r["failed"] >= 10, "nothing went wrong: this day tests nothing"
    if algo == "soxl_soxs":  # holds overnight: never with stops for more than it holds
        assert sum(n for _, n in r["working"]) <= sum(t["shares"] for t in r["open"])
    else:
        assert (r["open"], r["working"]) == ([], [])
    for t in r["trades"] + r["open"]:
        assert t["side"] == "long" or algo in SHORTS, t
        assert t["shares"] * t["entry_price"] <= 1.02 * most, t
