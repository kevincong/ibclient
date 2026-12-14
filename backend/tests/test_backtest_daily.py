"""The daily-close portfolio backtester (backtest/daily.py)."""

import json
import math
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from backtest import daily, daily_strategies
from backtest.data import DataStore

BACKEND = Path(__file__).resolve().parents[1]


def _dates(n: int, first: date = date(2024, 1, 29)) -> list[date]:
    out, d = [], first
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_hold_compounds_to_the_price_ratio_less_the_entry_cost():
    dates = _dates(5)
    prices = {"AAA": [100.0, 110.0, 99.0, 108.9, 121.0]}
    result = daily.backtest(
        dates, prices, daily_strategies.hold("AAA"), cash=None, cost_bps=10, schedule="daily"
    )
    equity = math.prod(1 + r for r in result.returns)
    # The entry's 10 bp comes off the first day's return (+10% -> +9.9%).
    assert equity == pytest.approx((1.10 - 0.001) * 121.0 / 110.0)
    assert sum(result.turnover) == pytest.approx(1.0)  # one entry, no re-trades


def test_weights_earn_from_the_next_day_only():
    dates = _dates(4)
    prices = {"AAA": [100.0, 200.0, 200.0, 100.0]}
    seen = []

    def strategy(ctx):
        seen.append(ctx.closes("AAA", 1)[-1])
        assert ctx.closes("AAA", ctx.i + 2) is None  # no bar before the first
        return {"AAA": 1.0} if ctx.i == 1 else {}

    result = daily.backtest(dates, prices, strategy, cash=None, cost_bps=0, schedule="daily")
    # Bought at day 1's close (200): misses day 1's +100%, takes day 2's 0%,
    # is out again before day 3's -50%.
    assert result.returns == [0.0, 0.0, 0.0]
    assert seen == [100.0, 200.0, 200.0, 100.0]  # each call saw today's close at most


def test_idle_weight_earns_cash_and_sharpe_is_over_cash():
    dates = _dates(6)
    prices = {"BIL": [100.0 * 1.001**k for k in range(6)], "AAA": [100.0] * 6}
    result = daily.backtest(dates, prices, lambda ctx: {}, cost_bps=0, schedule="daily")
    assert result.returns == pytest.approx([0.001] * 5)
    assert result.stats()["sharpe"] == 0.0  # all cash: no excess return


def test_monthly_schedule_rebalances_on_month_ends_and_drifts_between():
    dates = [date(2024, 1, 30), date(2024, 1, 31), date(2024, 2, 1), date(2024, 2, 29)]
    dates += [date(2024, 3, 1)]
    calls = []

    def strategy(ctx):
        calls.append(ctx.today)
        return {"AAA": 0.5, "BBB": 0.5}

    prices = {"AAA": [100.0, 100.0, 200.0, 200.0, 200.0], "BBB": [100.0] * 5}
    result = daily.backtest(dates, prices, strategy, cash=None, cost_bps=100, schedule="monthly")
    assert calls == [date(2024, 1, 30), date(2024, 1, 31), date(2024, 2, 29)]
    # Feb 1: AAA doubles, so the drifted weights are 2/3 and 1/3; the Feb 29
    # rebalance trades 1/6 out of AAA and 1/6 into BBB.
    assert result.turnover[2] == pytest.approx(1 / 3)
    assert result.returns[1] == pytest.approx(0.5)


def test_stats_on_a_known_series():
    result = daily.Result(
        dates=_dates(3),
        returns=[0.10, -0.10, 0.10],
        cash_returns=[0.0, 0.0, 0.0],
        turnover=[1.0, 0.0, 0.0],
    )
    s = result.stats()
    assert s["total"] == pytest.approx(1.1 * 0.9 * 1.1 - 1)
    assert s["max_dd"] == pytest.approx(0.10)
    assert result.stats(start=_dates(3)[1])["days"] == 2


def test_dual_momentum_keeps_its_seat_inside_the_margin():
    strategy = daily_strategies.dual_momentum(risk=("AAA", "BBB"), defensive="DEF", lookback=2)
    dates = _dates(4)
    prices = {
        "AAA": [100.0, 100.0, 110.0, 110.0],  # +10% then +10%
        "BBB": [100.0, 100.0, 109.0, 110.4],  # +9% then +10.4%: ahead by < 0.5%
        "BIL": [100.0] * 4,
        "DEF": [100.0] * 4,
    }
    ctx = daily.Context(dates, prices)
    ctx.i = 2
    assert strategy(ctx) == {"AAA": 1.0}
    ctx.i = 3
    assert strategy(ctx) == {"AAA": 1.0}  # BBB leads by 0.4%: AAA stays


def test_vix_term_reads_yesterdays_term_structure():
    """VIX closes at 16:15, after the close the strategy trades at: today's
    ratio must not decide today's weight."""
    strategy = daily_strategies.vix_term(threshold=1.0, days=1)
    dates = _dates(3)
    prices = {
        "SPY": [100.0] * 3,
        "BIL": [100.0] * 3,
        "VIX": [15.0, 30.0, 15.0],  # inverted only on day 1
        "VIX3M": [18.0, 20.0, 18.0],
    }
    ctx = daily.Context(dates, prices)
    ctx.i = 0
    assert strategy(ctx) == {"BIL": 1.0}  # no yesterday yet
    ctx.i = 1
    assert strategy(ctx) == {"SPY": 1.0}  # day 0 calm; day 1's inversion not seen yet
    ctx.i = 2
    assert strategy(ctx) == {"BIL": 1.0}  # day 1 inverted
    two_day = daily_strategies.vix_term(days=2)  # mean of 15/18 and 30/20 = 1.17
    assert two_day(ctx) == {"BIL": 1.0}


def test_vol_managed_scales_by_yesterdays_vix():
    strategy = daily_strategies.vol_managed(target=15.0)
    ctx = daily.Context(_dates(3), {"VIX": [30.0, 10.0, 50.0], "SPY": [1.0] * 3})
    ctx.i = 1
    assert strategy(ctx) == {"SPY": 0.5, "BIL": 0.5}  # 15 / 30
    ctx.i = 2
    assert strategy(ctx) == {"SPY": 1.0, "BIL": 0.0}  # capped at 1


def test_build_names_index_symbols_of_vix_strategies():
    _, symbols = daily_strategies.build("vix_term", ["back=vix9d"])
    assert symbols == ["SPY", "BIL", "VIX", "VIX9D"]
    _, symbols = daily_strategies.build("vol_managed")
    assert symbols == ["SPY", "BIL", "VIX"]


def test_build_parses_specs_and_names_needed_symbols():
    _, symbols = daily_strategies.build("mix:spy=0.6,agg=0.4")
    assert symbols == ["SPY", "AGG"]
    _, symbols = daily_strategies.build("tsmom", ["symbols=SPY,GLD", "lookback=126"])
    assert symbols == ["SPY", "GLD", "BIL"]
    with pytest.raises(SystemExit):
        daily_strategies.build("nope")


def test_cli_reports_strategy_and_baselines(tmp_path):
    store = DataStore(str(tmp_path))
    dates = _dates(300, date(2023, 1, 2))
    for symbol, drift in (("SPY", 1.0004), ("AGG", 1.0001), ("BIL", 1.00015)):
        rows = [
            {"date": str(d), "open": 1, "high": 1, "low": 1, "close": 100 * drift**k, "volume": 0}
            for k, d in enumerate(dates)
        ]
        store.save(symbol, rows, "1day")
    out = tmp_path / "stats.json"
    run = subprocess.run(
        [
            sys.executable, "-m", "backtest", "daily", "tsmom", "--data", str(tmp_path),
            "--set", "symbols=SPY,AGG", "--set", "lookback=60", "--split", "2023-09-01",
            "--json", str(out),
        ],
        cwd=BACKEND, capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert "before split" in run.stdout and "mix:SPY=0.6,AGG=0.4" in run.stdout
    stats = json.loads(out.read_text())
    assert set(stats) == {"tsmom", "hold:SPY", "mix:SPY=0.6,AGG=0.4"}
    assert stats["hold:SPY"]["all"]["cagr"] > 0


def test_cli_names_missing_daily_bars(tmp_path):
    run = subprocess.run(
        [sys.executable, "-m", "backtest", "daily", "hold:QQQ", "--data", str(tmp_path)],
        cwd=BACKEND, capture_output=True, text=True,
    )  # fmt: skip
    assert run.returncode != 0 and "no daily bars for" in run.stderr


def test_a_held_symbol_without_a_price_is_counted_and_warned():
    """A symbol whose bars start later than the run earned 0 while held, silently (dm_adj's IEF
    starts 2017-08-03, the dual momentum run 2006): the days are counted and the CLI warns."""
    dates = _dates(6)
    prices = {"AAA": [None, None, None, 100.0, 110.0, 121.0], "BBB": [100.0] * 6}
    result = daily.backtest(
        dates, prices, daily_strategies.hold("AAA"), cash=None, cost_bps=0, schedule="daily"
    )
    assert result.returns[:3] == [0.0, 0.0, 0.0]  # returns unchanged: still 0 without a price
    assert result.unpriced == {"AAA": [3, dates[1], dates[3]]}  # day 3: no close the day before
    (line,) = result.unpriced_warnings()
    assert (
        line
        == f"held AAA on 3 day(s) without a price ({dates[1]}..{dates[3]}): counted as a 0 return"
    )
    held = daily.backtest(
        dates, prices, daily_strategies.hold("BBB"), cash=None, cost_bps=0, schedule="daily"
    )
    assert held.unpriced == {} and held.unpriced_warnings() == []  # priced throughout: no warning


def test_cli_warns_when_a_held_symbol_has_no_price(tmp_path):
    store = DataStore(str(tmp_path))
    dates = _dates(80, date(2023, 1, 2))
    for symbol, first in (("SPY", 0), ("LATE", 40)):
        rows = [
            {"date": str(d), "open": 1, "high": 1, "low": 1, "close": 100 + k, "volume": 0}
            for k, d in enumerate(dates) if k >= first
        ]  # fmt: skip
        store.save(symbol, rows, "1day")
    out = tmp_path / "stats.json"
    run = subprocess.run(
        [
            sys.executable, "-m", "backtest", "daily", "hold:LATE", "--data", str(tmp_path),
            "--vs", "hold:SPY", "--cash", "", "--json", str(out),
        ],
        cwd=BACKEND, capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert "warning: hold:LATE: held LATE on 40 day(s) without a price" in run.stdout
    assert "hold:SPY: held" not in run.stdout
    stats = json.loads(out.read_text())
    assert (
        stats["hold:LATE"]["unpriced"]["LATE"]["days"] == 40 and "unpriced" not in stats["hold:SPY"]
    )
