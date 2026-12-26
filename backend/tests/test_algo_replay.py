"""Every intraday algo replayed for a synthetic trading day, and for a half day, through the simulated
backend.

The algos run unmodified against ``SimBackend`` on simulated time (``backtest.runner``). The data is
synthetic (``fetch.generate``), so this says nothing about profit; it is the regression net that a
change to an algo, the client, the ledger, the broker simulation or the clock cannot silently break
a whole algo: each must finish the day without an error, be out of everything by the close (these are
intraday algos; on the day before Christmas that is 13:00), tag every order with its own key, book every trade consistently (shares, fees,
times, pnl = price move x shares - fees), be reproducible per seed, and actually send requests.
A day that happens to produce no trade still checks the run; the algos that trade on a day are
listed in ``DAYS`` so a regression that silences one of them fails here.

The daily algos (dual momentum, pairs, RSI) hold for days and are covered by their own tests and
``python -m backtest daily``; ``news_sentiment`` needs a headline archive.
"""

from datetime import date, datetime, time

import pytest
from backtest import fetch, runner
from backtest.data import DataStore

from app.core.market_calendar import NY, rth_close

NAMES = ["SPY", "QQQ", "SOXL", "SOXS", "TSLA", "NVDA", "AMD", "META", "AAA", "BBB"]
INTRADAY = [
    "gap_continuation",
    "orb",
    "order_flow_imbalance",
    "soxl_soxs",
    "top_trade_rate",
    "vwap_reversion",
]
# VWAP's usual range from the one session there is before the day, instead of 14
OVERRIDES = {
    "vwap_reversion": {"NOISE_DAYS": 1},
    # its old, intraday rule; the one it runs holds overnight: test_soxl_after_fall.py
    "soxl_soxs": {"RULE": "momentum", "STOP_LOSS_PCT": 0.03},
}
# (the day, the seed of its made-up prices) -> the algos that trade on it
DAYS = {
    (date(2026, 11, 10), 7): {"orb", "order_flow_imbalance", "top_trade_rate", "vwap_reversion"},
    # Two days that close at 13:00, on which ORB (the first), VWAP (the second), gap and top trade rate (both)
    # still hold something shortly before: one that forgot about the early close is left with a position.
    (date(2026, 12, 24), 98): {"gap_continuation", "orb", "order_flow_imbalance", "top_trade_rate"},
    (date(2026, 12, 24), 39): {"gap_continuation", "orb", "top_trade_rate", "vwap_reversion"},
}


@pytest.fixture(scope="module", params=DAYS, ids=str)
def day(request, tmp_path_factory):
    """(the day, its data, the algos that trade on it)"""
    s = DataStore(str(tmp_path_factory.mktemp("replay") / "gen"))
    when, seed = request.param
    fetch.generate(s, NAMES, 2, when, seed=seed, say=lambda _: None)
    return when, s, DAYS[request.param]


def replay(day, algo):
    when, store, _ = day
    (label, start, end) = runner.windows(store, when, when, (time(9, 25), time(16, 5)), False)[0]
    task = {"algo": algo, "data_dir": store.root, "label": label, "start": start, "end": end}
    return runner.run_window(task | {"overrides": OVERRIDES.get(algo, {})})


@pytest.mark.parametrize("algo", INTRADAY)
def test_an_intraday_algo_runs_a_whole_day_and_books_consistently(day, algo):
    r, close = replay(day, algo), datetime.combine(day[0], rth_close(day[0]), NY)
    assert r["error"] is None, r["error"]
    assert r["open"] == [], "an intraday algo must be flat at the close"
    assert r["requests"] > 10, "the algo never talked to the backend"
    if algo in day[2]:
        assert r["trades"], f"{algo} traded on this day before and no longer does"
    for t in r["trades"]:
        assert t["ref"] == f"algo:{algo}"
        assert t["shares"] > 0 and t["fees"] >= 0
        assert algo != "gap_continuation" or t["exit_type"] in ("MOC", "STP"), t  # the auction
        assert t["entry_time"] <= t["exit_time"]
        assert datetime.fromisoformat(t["exit_time"]) <= close, "out by the close"
        move = (t["exit_price"] - t["entry_price"]) * (1 if t["side"] == "long" else -1)
        assert t["pnl"] == pytest.approx(move * t["shares"] - t["fees"], abs=0.05), t
    assert r["executions"] >= 2 * len(r["trades"])  # an entry and an exit fill per trip


@pytest.mark.parametrize("algo", INTRADAY)
def test_a_replay_is_reproducible(day, algo):
    first, again = replay(day, algo), replay(day, algo)
    assert first["trades"] == again["trades"] and first["requests"] == again["requests"]
