"""Point-in-time index membership in the daily backtester (backtest/universe.py)."""

import json
import subprocess
import sys
from datetime import date

import pytest
from backtest import daily, daily_strategies
from backtest.data import DataStore
from backtest.universe import Membership
from test_backtest_daily import BACKEND, _dates


def _csv(tmp_path, rows):
    path = tmp_path / "members.csv"
    path.write_text("date,tickers\n" + "".join(f'{d},"{t}"\n' for d, t in rows))
    return str(path)


def test_membership_is_the_latest_snapshot_on_or_before_the_day(tmp_path):
    m = Membership.load(_csv(tmp_path, [("2020-01-02", "AAA,BRK.B"), ("2020-06-01", "AAA,CCC")]))
    assert m.on(date(2019, 12, 31)) == frozenset()
    assert m.on(date(2020, 1, 2)) == {"AAA", "BRK B"}  # share classes the IB way
    assert m.on(date(2020, 5, 29)) == {"AAA", "BRK B"}
    assert m.on(date(2020, 6, 1)) == {"AAA", "CCC"}
    assert m.ever(date(2020, 3, 1)) == {"AAA", "BRK B", "CCC"}
    assert m.ever(end=date(2020, 3, 1)) == {"AAA", "BRK B"}


def test_strategy_picks_only_from_todays_members_with_a_bar():
    """A symbol dropped from the index is sold at the next rebalance even
    though it still trades; a member with no bar (delisted, unpriced) isn't
    offered, and the coverage says what share of the index that was."""
    dates = _dates(6, date(2024, 1, 29))  # Jan 29 .. Feb 5: one month-end
    feb = dates[3]
    universe = Membership(
        [
            (dates[0], frozenset({"AAA", "BBB", "DEAD"})),
            (feb, frozenset({"AAA", "CCC", "DEAD"})),
        ]
    )
    prices = {s: [100.0] * 6 for s in ("AAA", "BBB", "CCC")}
    seen = []

    def strategy(ctx):
        seen.append((ctx.today, ctx.members))
        return daily_strategies.equal_weight_members()(ctx)

    result = daily.backtest(dates, prices, strategy, cash=None, cost_bps=0, universe=universe)
    # Called on the first day and on the Jan 31 month-end (Feb's snapshot not yet in force).
    assert seen == [(dates[0], ["AAA", "BBB"]), (dates[2], ["AAA", "BBB"])]
    assert [(n, priced) for _, n, priced in result.coverage] == [(3, 2), (3, 2)]
    assert result.coverage_stats()["min"] == pytest.approx(2 / 3)

    seen.clear()
    daily.backtest(dates, prices, strategy, start=feb, cash=None, cost_bps=0, universe=universe)
    assert seen == [(feb, ["AAA", "CCC"])]  # BBB left the index, CCC joined


def test_no_universe_means_no_members():
    ctx = daily.Context(_dates(2), {"AAA": [1.0, 1.0]})
    assert ctx.members == []


def test_cli_universe_runs_the_point_in_time_baseline(tmp_path):
    store = DataStore(str(tmp_path / "data"))
    dates = _dates(300, date(2023, 1, 2))
    for symbol, drift in (("SPY", 1.0004), ("BIL", 1.00015), ("AAA", 1.001), ("BBB", 0.999)):
        rows = [
            {"date": str(d), "open": 1, "high": 1, "low": 1, "close": 100 * drift**k, "volume": 0}
            for k, d in enumerate(dates)
        ]
        store.save(symbol, rows, "1day")
    members = _csv(tmp_path, [("2023-01-02", "AAA,BBB,GONE")])
    out = tmp_path / "stats.json"
    run = subprocess.run(
        [
            sys.executable, "-m", "backtest", "daily", "ew:members", "--data", str(tmp_path / "data"),
            "--universe", members, "--vs", "hold:SPY", "--json", str(out),
        ],
        cwd=BACKEND, capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert "3 members in the period, 2 with daily bars" in run.stdout
    stats = json.loads(out.read_text())
    assert stats["ew:members"]["coverage"]["median"] == pytest.approx(2 / 3)
    assert stats["ew:members"]["all"]["days"] > 200


def test_cli_ew_members_needs_a_universe(tmp_path):
    store = DataStore(str(tmp_path))
    rows = [
        {"date": str(d), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 0} for d in _dates(5)
    ]
    for symbol in ("SPY", "BIL"):
        store.save(symbol, rows, "1day")
    run = subprocess.run(
        [sys.executable, "-m", "backtest", "daily", "ew:members", "--data", str(tmp_path), "--vs", "hold:SPY"],
        cwd=BACKEND, capture_output=True, text=True,
    )  # fmt: skip
    assert run.returncode != 0 and "needs --universe" in run.stderr


def test_suspect_moves_flags_member_jumps_and_drop_blanks_them():
    """An unadjusted 4:1 split while in the index is flagged; the same jump
    outside membership isn't; dropping it zeroes that day's return."""
    dates = _dates(4, date(2024, 1, 29))
    universe = Membership([(dates[0], frozenset({"AAA"})), (dates[3], frozenset({"BBB"}))])
    prices = {"AAA": [100.0, 25.0, 25.0, 25.0], "BBB": [10.0, 40.0, 40.0, 40.0]}
    moves = daily.suspect_moves(dates, prices, universe)
    assert moves == [("AAA", dates[1], 0.25)]
    daily.drop_moves(prices, dates, moves)
    hold = daily.backtest(
        dates, prices, daily_strategies.hold("AAA"), cash=None, cost_bps=0, schedule="daily"
    )
    assert hold.returns == [0.0, 0.0, 0.0]
