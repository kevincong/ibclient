"""Point-in-time index membership in the daily backtester (backtest/universe.py)."""

import json
import subprocess
import sys
from datetime import date

import pytest
from backtest import columnar, daily, daily_strategies
from backtest.data import DataStore
from backtest.universe import Membership
from test_backtest_daily import BACKEND, _dates


def _csv(tmp_path, rows):
    path = tmp_path / "members.csv"
    path.write_text("date,tickers\n" + "".join(f'{d},"{t}"\n' for d, t in rows))
    columnar.convert_in_place(str(path))  # stored as members.parquet, read under its CSV name
    return str(path)


def test_a_csv_only_download_is_refused_with_the_convert_command(tmp_path):
    path = tmp_path / "members.csv"
    path.write_text('date,tickers\n2020-01-02,"AAA"\n')
    with pytest.raises(columnar.UnconvertedCSV, match="convert_in_place"):
        Membership.load(str(path))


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
    assert moves == [("AAA", dates[1], 0.25, "split")]
    daily.drop_moves(prices, dates, moves)
    hold = daily.backtest(
        dates, prices, daily_strategies.hold("AAA"), cash=None, cost_bps=0, schedule="daily"
    )
    assert hold.returns == [0.0, 0.0, 0.0]


def test_classify_move_tells_glitches_splits_and_real_moves():
    # CMCSA 2017-02-17: one bar at half price, back the next day.
    assert daily.classify_move([27.24, 13.50, 27.16], 1) == "glitch"
    assert daily.classify_move([27.24, 13.50, 27.16], 2) == "glitch"
    # VFC 2013-12-23: a 4:1 split left unadjusted; the step stays.
    assert daily.classify_move([195.63, 48.52, 48.71], 1) == "split"
    # A 2:1 reverse-split-like step up that stays.
    assert daily.classify_move([14.0, 28.14, 26.83], 1) == "split"
    # x2.77 that doesn't revert and isn't a split ratio.
    assert daily.classify_move([62.96, 174.38, 133.32], 1) == "move"
    # The last bar has no next one: never a glitch.
    assert daily.classify_move([10.0, 30.0], 1) == "split"


def test_suspect_moves_without_a_universe_checks_every_symbol():
    dates = _dates(3, date(2024, 1, 29))
    prices = {"AAA": [10.0, 3.0, 10.0], "BBB": [10.0, 10.5, 10.0]}
    assert daily.suspect_moves(dates, prices) == [
        ("AAA", dates[1], 0.3, "glitch"),
        ("AAA", dates[2], 10.0 / 3.0, "glitch"),  # the recovery bar
    ]
    line = daily.describe_moves(daily.suspect_moves(dates, prices))
    assert line.startswith("2 daily moves above x2 or below x0.4 (2 glitch)")


def _save(store, symbol, dates, volume, drift=1.0):
    """Daily bars at $100 (drifting) with ``volume(i)`` shares on day i."""
    rows = [
        {
            "date": str(d),
            "open": 1,
            "high": 1,
            "low": 1,
            "close": 100 * drift**i,
            "volume": volume(i),
        }
        for i, d in enumerate(dates)
    ]
    store.save(symbol, rows, "1day")


def test_suspect_members_judges_a_ticker_on_its_own_days_in_the_index(tmp_path):
    """A real member trades tens of millions a day. The bars of a company that took over the ticker
    don't, and only the days in the index count: what the ticker trades later says nothing."""
    store, dates = DataStore(str(tmp_path)), _dates(40, date(2024, 1, 1))
    thin, thick = 1_000, 1_000_000  # x $100: 0.1M / 100M a day
    _save(store, "REUSED", dates, lambda i: thin if i < 20 else thick)
    _save(store, "REAL", dates, lambda i: thick if i < 20 else thin)
    _save(store, "OUTSIDER", dates, lambda i: thin)
    _save(store, "NOVOLUME", dates, lambda i: 0)
    universe = Membership(
        [
            (dates[0], frozenset({"REUSED", "REAL", "NOVOLUME"})),
            (dates[20], frozenset({"NOVOLUME"})),
        ]
    )
    symbols = ["NOVOLUME", "OUTSIDER", "REAL", "REUSED"]
    found = daily.suspect_members(store, symbols, universe)
    assert found == [("REUSED", 20, 100_000.0)]
    assert "REUSED $0.1M over 20 days" in daily.describe_members(found, store)
    # Only the run's own period is judged.
    assert daily.suspect_members(store, symbols, universe, start=dates[20]) == []
    assert daily.suspect_members(store, symbols, universe, end=dates[4]) == [
        ("REUSED", 5, 100_000.0)
    ]


def test_cli_warns_of_a_reused_ticker_and_drop_suspect_leaves_it_out(tmp_path):
    """The other company's bars never double in a day, so the daily-move check stays silent."""
    store, dates = DataStore(str(tmp_path / "data")), _dates(300, date(2023, 1, 2))
    for symbol, drift in (("SPY", 1.0004), ("BIL", 1.00015), ("AAA", 1.001)):
        _save(store, symbol, dates, lambda i: 1_000_000, drift)
    _save(store, "PARA", dates, lambda i: 10, 0.99)
    (tmp_path / "data" / "contracts.json").write_text(
        json.dumps({"PARA": {"longName": "PARABOLIC TECHNOLOGIES INC"}})
    )
    members = _csv(tmp_path, [("2023-01-02", "AAA,PARA")])

    def run(*extra):
        out = tmp_path / "stats.json"
        done = subprocess.run(
            [
                sys.executable, "-m", "backtest", "daily", "ew:members", "--data", str(tmp_path / "data"),
                "--universe", members, "--vs", "hold:AAA", "--json", str(out), *extra,
            ],
            cwd=BACKEND, capture_output=True, text=True, check=True,
        )  # fmt: skip
        return done.stdout, json.loads(out.read_text())

    text, stats = run()
    assert (
        "PARA $0.0M over 300 days (PARABOLIC TECHNOLOGIES INC); --drop-suspect leaves them out"
        in text
    )
    assert "daily moves above" not in text
    assert stats["ew:members"]["all"]["total"] < stats["hold:AAA"]["all"]["total"]
    text, stats = run("--drop-suspect")
    assert "(PARABOLIC TECHNOLOGIES INC); left out" in text
    assert stats["ew:members"]["coverage"]["median"] == pytest.approx(1 / 2)
    assert stats["ew:members"]["all"]["total"] == pytest.approx(
        stats["hold:AAA"]["all"]["total"], abs=0.01
    )
