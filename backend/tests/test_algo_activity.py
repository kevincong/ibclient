"""scripts/algo_activity.py: per-algo daily counts, grouped skip reasons and the IDLE flag."""

import importlib.util
import os
import sys
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("algo_activity", SCRIPTS / "algo_activity.py")
aa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(aa)


def _log(folder, name, lines, written):
    path = folder / name
    path.write_text("".join(f"{x}\n" for x in lines))
    ts = datetime.fromisoformat(written).replace(tzinfo=aa.day_lines.__globals__["NY"]).timestamp()
    os.utime(path, (ts, ts))


def test_symbols_and_numbers_are_blanked_so_one_reason_counts_once():
    assert aa.reason("[QQQ] skip: width 5.00 > $300 budget") == aa.reason(
        "[SPY] skip: width 2.50 > $300 budget"
    )
    assert aa.reason("[QQQ] skip: width 5.00 > $300 budget") == "skip: width # > # budget"


def test_a_days_counts_and_last_fill(tmp_path):
    _log(tmp_path, "orb_20261130_092000.log", [
        "[11-30 09:20:00] algo running via http://localhost:8000",
        "[11-30 09:46:01] [AAPL] BUY 10 @ 200.00",
        "[11-30 09:46:02] [AAPL] entered 10 @ 200.00 stop 198.00",
        "[11-30 10:00:00] [MSFT] skip: no breakout",
        "[11-30 10:05:00] [NVDA] skip: no breakout",
        "[11-30 15:55:00] [AAPL] exited ~@ 201 realized=+10.00",
    ], "2026-11-30T15:55:00")  # fmt: skip
    act = aa.activity("orb", "2026-11-30", str(tmp_path))
    assert act["kinds"]["fill"] == 1 and act["kinds"]["skip"] == 2 and act["kinds"]["exit"] == 1
    assert act["last_fill"] == "09:46:02" and act["skips"].most_common(1) == [
        ("skip: no breakout", 2)
    ]


def test_idle_after_three_trading_days_without_a_fill_with_its_reasons(tmp_path):
    lines = ["[11-25 09:00:00] algo running"]
    for d in ("11-25", "11-27", "11-30"):  # 11-26 is Thanksgiving
        lines += [
            f"[{d} 10:00:0{i}] [QQQ] skip: one unit risks {500 + i} over the 300 budget"
            for i in range(3)
        ]
    _log(tmp_path, "option_regime_20261125_090000.log", lines, "2026-11-30T10:00:02")
    text = aa.report("2026-11-30", str(tmp_path), idle_days=3)
    line = next(x for x in text.splitlines() if "IDLE option_regime" in x)
    assert (
        "no fill in 3 trading days" in line
        and "'skip: one unit risks # over the # budget' x9" in line
    )
    # a fill on one of the days clears it
    lines.append("[11-27 11:00:00] [QQQ] filled combo 1 @ 1.20")
    _log(tmp_path, "option_regime_20261125_090000.log", lines, "2026-11-30T10:00:02")
    assert "IDLE option_regime" not in aa.report("2026-11-30", str(tmp_path), idle_days=3)


def test_idle_follows_the_horizon_but_the_days_skips_always_show(tmp_path):
    """option_regime is multi-week: 3 quiet days are not IDLE by default, but the day's skips are listed."""
    lines = ["[11-25 09:00:00] algo running"]
    for d in ("11-25", "11-27", "11-30"):
        lines.append(f"[{d} 10:00:00] [QQQ] skip: option quotes not live")
    _log(tmp_path, "option_regime_20261125_090000.log", lines, "2026-11-30T10:00:00")
    text = aa.report("2026-11-30", str(tmp_path))
    assert "IDLE option_regime" not in text
    assert "      skips: 'skip: option quotes not live' x1" in text
    assert (
        aa.IDLE_DAYS["Multi-week"] == 20
        and aa.IDLE_DAYS["Overnight"] == 45
        and aa.IDLE_DAYS["Intraday"] == 3
    )
