"""Every intraday algo replayed for one synthetic trading day through the simulated backend.

The algos run unmodified against ``SimBackend`` on simulated time (``backtest.runner``). The data is
synthetic (``fetch.generate``), so this says nothing about profit; it is the regression net that a
change to an algo, the client, the ledger, the broker simulation or the clock cannot silently break
a whole algo: each must finish the day without an error, leave nothing open at the close (these are
intraday algos), tag every order with its own key, book every trade consistently (shares, fees,
times, pnl = price move x shares - fees), be reproducible per seed, and actually send requests.
A day that happens to produce no trade still checks the run; the algos that trade on this day are
listed in ``TRADES`` so a regression that silences one of them fails here.

The daily algos (dual momentum, pairs, RSI) hold for days and are covered by their own tests and
``python -m backtest daily``; ``news_sentiment`` needs a headline archive.
"""

from datetime import date, time

import pytest
from backtest import fetch, runner
from backtest.data import DataStore

DAY = date(2026, 11, 10)
NAMES = ["SPY", "QQQ", "SOXL", "SOXS", "TSLA", "NVDA", "AMD", "META", "AAA", "BBB"]
# algo -> (does it trade on this synthetic day with seed 5)
INTRADAY = {
    "top_trade_rate": True,
    "orb": True,
    "vwap_reversion": True,
    "gap_continuation": False,
    "order_flow_imbalance": False,
    "soxl_soxs": False,
}


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    s = DataStore(str(tmp_path_factory.mktemp("replay") / "gen"))
    fetch.generate(s, NAMES, 2, DAY, seed=5, say=lambda _: None)
    return s


def replay(store, algo):
    (label, start, end) = runner.windows(store, DAY, DAY, (time(9, 25), time(16, 5)), False)[0]
    task = {"algo": algo, "data_dir": store.root, "label": label, "start": start, "end": end}
    return runner.run_window(task)


@pytest.mark.parametrize("algo", sorted(INTRADAY))
def test_an_intraday_algo_runs_a_whole_day_and_books_consistently(store, algo):
    r = replay(store, algo)
    assert r["error"] is None, r["error"]
    assert r["open"] == [], "an intraday algo must be flat at the close"
    assert r["requests"] > 10, "the algo never talked to the backend"
    if INTRADAY[algo]:
        assert r["trades"], f"{algo} traded on this day before and no longer does"
    for t in r["trades"]:
        assert t["ref"] == f"algo:{algo}"
        assert t["shares"] > 0 and t["fees"] >= 0
        assert t["entry_time"] <= t["exit_time"]
        move = (t["exit_price"] - t["entry_price"]) * (1 if t["side"] == "long" else -1)
        assert t["pnl"] == pytest.approx(move * t["shares"] - t["fees"], abs=0.05), t
    assert r["executions"] >= 2 * len(r["trades"])  # an entry and an exit fill per trip


@pytest.mark.parametrize("algo", sorted(INTRADAY))
def test_a_replay_is_reproducible(store, algo):
    first, again = replay(store, algo), replay(store, algo)
    assert first["trades"] == again["trades"] and first["requests"] == again["requests"]
