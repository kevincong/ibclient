"""scripts/pnl_check.py: which day a run log's time-only lines belong to."""

import importlib.util
import os
from datetime import datetime
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pnl_check.py"
spec = importlib.util.spec_from_file_location("pnl_check", SCRIPT)
pc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pc)


def _log(folder, name, lines, written):
    path = folder / name
    path.write_text("".join(f"{x}\n" for x in lines))
    ts = datetime.fromisoformat(written).replace(tzinfo=pc.NY).timestamp()
    os.utime(path, (ts, ts))
    return path


def test_a_log_silent_over_the_weekend_books_mondays_exits_on_monday(tmp_path):
    """Started Fri 11-27 21:31, nothing until Monday: one midnight wrap for three days."""
    _log(tmp_path, "gap_continuation_20261127_213100.log", [
        "[21:31:00] algo running via http://localhost:8000",
        "[15:55:08] [MUU] exited ~@ 12.45 realized=+37.64 (eod-flatten)",
        "[15:55:09] [TSLL] exited ~@ 11.29 realized=+50.14 (eod-flatten)",
    ], "2026-11-30T15:55:09")  # fmt: skip
    assert pc.logged("gap_continuation", "2026-11-30", str(tmp_path)) == (87.78, 2)
    assert pc.logged("gap_continuation", "2026-11-28", str(tmp_path)) == (0.0, 0)


def test_earlier_days_keep_their_wrap_count_and_dated_lines_their_date(tmp_path):
    _log(tmp_path, "orb_20261124_082200.log", [
        "[08:22:00] algo running",
        "[11:00:00] [AAPL] exited ~@ 1 realized=+1.00",  # 11-24
        "[10:00:00] [BA] exited ~@ 1 realized=+2.00",  # wrap: 11-25
        "[11-25 12:00:00] [F] exited ~@ 1 realized=+4.00",  # dated
        "[09:00:00] [META] exited ~@ 1 realized=+8.00",  # wrap: after it, the last write
    ], "2026-11-27T09:00:00")  # fmt: skip
    assert pc.logged("orb", "2026-11-24", str(tmp_path)) == (1.0, 1)
    assert pc.logged("orb", "2026-11-25", str(tmp_path)) == (6.0, 2)
    assert pc.logged("orb", "2026-11-27", str(tmp_path)) == (8.0, 1)
    assert pc.logged("orb", "2026-11-26", str(tmp_path)) == (0.0, 0)


def test_a_log_written_the_day_it_started_is_unchanged(tmp_path):
    _log(tmp_path, "vwap_reversion_20261130_093000.log", [
        "[09:30:00] algo running",
        "[10:15:00] [DIA] exited ~@ 1 realized=-0.76",
    ], "2026-11-30T10:15:00")  # fmt: skip
    assert pc.logged("vwap_reversion", "2026-11-30", str(tmp_path)) == (-0.76, 1)


def test_dated_lines_cross_the_year_end(tmp_path):
    _log(tmp_path, "soxl_soxs_20261231_200000.log", [
        "[12-31 20:00:00] algo running",
        "[01-04 10:00:00] [SOXL] exited ~@ 1 realized=+3.00",
    ], "2027-01-04T10:00:00")  # fmt: skip
    assert pc.logged("soxl_soxs", "2027-01-04", str(tmp_path)) == (3.0, 1)
    assert pc.day_lines("soxl_soxs", "2026-12-31", str(tmp_path)) == [
        "[12-31 20:00:00] algo running"
    ]


def test_a_rotation_sell_is_an_exit(tmp_path):
    """12-10: dual momentum's EFA -> IEF rotation logged 'rotated out ... realized=-53.34 net'; the
    check counted 0 exits for it and flagged the day."""
    _log(tmp_path, "etf_dual_momentum_20261208_193305.log", [
        "[12-08 19:33:05] algo running via http://localhost:8000",
        "[12-10 15:40:13] [EFA] rotated out: SOLD 19 @ ~98.80 (fills @ 98.85) realized=-53.34 net",
        "[12-10 15:40:13] [IEF] rotated in: BOUGHT 21 @ ~91.50",
    ], "2026-12-10T15:40:13")  # fmt: skip
    assert pc.logged("etf_dual_momentum", "2026-12-10", str(tmp_path)) == (-53.34, 1)


def test_the_once_a_day_algos_date_their_log_lines(capsys):
    """They decide about the same minute each day, so time-only stamps don't wrap between days and
    every day after the last wrap took the file's last-write date: 12-09's 15:40:09 line read as
    12-10's. Dated stamps carry their own day."""
    import importlib

    for name in (
        "etf_dual_momentum_algo",
        "pairs_stat_arb_algo",
        "rsi_pullback_algo",
        "option_regime_algo",
    ):
        module = importlib.import_module(name)
        module.log("probe")
        line = capsys.readouterr().out.strip().splitlines()[-1]
        st = pc.STAMP.match(line)
        assert st and st[1], f"{name} logs a time-only stamp: {line}"
