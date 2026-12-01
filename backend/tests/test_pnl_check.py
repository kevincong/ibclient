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
