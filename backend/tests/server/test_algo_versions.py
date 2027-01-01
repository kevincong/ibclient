"""Each algo is judged on the trades its current version entered (app/core/algo_versions.py)."""

from datetime import date

from backtest.performance import scorecard

from app.core import algo_versions
from app.core.market_calendar import is_trading_day
from app.services.algos import algo_service


def test_every_trading_algo_has_a_history_of_trading_days_in_order():
    for algo in algo_service.ALGOS:
        key = algo["key"]
        if algo.get("trades", True) and not key.startswith("agent_") and key != "futures_trend":
            days = [date.fromisoformat(d) for d, _ in algo_versions.VERSIONS[key]]
            assert days == sorted(set(days)), key
            assert all(is_trading_day(d) for d in days), key
    assert set(algo_versions.VERSIONS) <= {a["key"] for a in algo_service.ALGOS}


def test_an_algo_without_a_history_is_version_1_of_all_time():
    assert algo_versions.current("nothing") == (1, "", "")


def test_the_scorecard_counts_the_current_versions_trades_apart_from_older_ones(monkeypatch):
    def trade(day, pnl):
        at = f"{day}T10:00:00-05:00"
        return {
            "entry_time": at,
            "exit_time": at,
            "pnl": pnl,
            "fees": 1.0,
            "by_hand": False,
            "symbol": "X",
        }

    monkeypatch.setitem(
        algo_versions.VERSIONS, "toy", [("2026-12-01", "old"), ("2026-12-28", "new")]
    )
    closed = [trade("2026-12-21", -50.0), trade("2026-12-29", 3.0)]
    monkeypatch.setattr(
        scorecard, "_trades", lambda *_: (["2026-12-29"], [], [], [], [], {"toy": (closed, [])})
    )

    (row,) = scorecard.build("unused", "2026-12-29")

    assert (row["version"], row["version_since"], row["version_what"]) == (2, "2026-12-28", "new")
    assert (row["version_trades"], row["version_net"], row["version_fees"]) == (1, 3.0, 1.0)
    assert (row["all_trades"], row["all_net"]) == (2, -47.0)
    report = scorecard.format_report("2026-12-29", [row], 2)
    assert "v2: 1 trades +3.00 (older versions: 1 trades -50.00)" in report
