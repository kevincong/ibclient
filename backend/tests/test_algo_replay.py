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
# the day -> (the seed of its made-up prices, the algos that trade on it)
DAYS = {
    date(2026, 11, 10): (5, {"orb", "top_trade_rate", "vwap_reversion"}),
    # Closes at 13:00. With this seed ORB, gap and top trade rate still hold something shortly before, and
    # VWAP would enter too late to get out: one that forgot about the early close is left with a position.
    date(2026, 12, 24): (21, {"gap_continuation", "orb", "order_flow_imbalance", "top_trade_rate"}),
}


@pytest.fixture(scope="module", params=DAYS, ids=str)
def day(request, tmp_path_factory):
    """(the day, its data)"""
    s = DataStore(str(tmp_path_factory.mktemp("replay") / "gen"))
    fetch.generate(s, NAMES, 2, request.param, seed=DAYS[request.param][0], say=lambda _: None)
    return request.param, s


def replay(day, algo):
    when, store = day
    (label, start, end) = runner.windows(store, when, when, (time(9, 25), time(16, 5)), False)[0]
    task = {"algo": algo, "data_dir": store.root, "label": label, "start": start, "end": end}
    return runner.run_window(task)


@pytest.mark.parametrize("algo", INTRADAY)
def test_an_intraday_algo_runs_a_whole_day_and_books_consistently(day, algo):
    r, close = replay(day, algo), datetime.combine(day[0], rth_close(day[0]), NY)
    assert r["error"] is None, r["error"]
    assert r["open"] == [], "an intraday algo must be flat at the close"
    assert r["requests"] > 10, "the algo never talked to the backend"
    if algo in DAYS[day[0]][1]:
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
