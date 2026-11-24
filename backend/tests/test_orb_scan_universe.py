"""ORB with its universe from a recorded scan, end to end in the backtester."""

import re
from datetime import date, datetime, time

from backtest import fetch, runner, scans
from backtest.data import DataStore

from app.core.market_calendar import NY

DAY = date(2026, 11, 24)
CODE = "SCAN_stVolumeVsAvg5min_DESC"


def _snapshot(folder, slot: str, second: int, symbols: list[str]) -> None:
    h, m = map(int, slot.split(":"))
    ts = datetime(DAY.year, DAY.month, DAY.day, h, m, second, tzinfo=NY).timestamp()
    rows = [
        {"ts": ts, "ny": "", "slot": slot, "rank": i, "symbol": s} for i, s in enumerate(symbols)
    ]
    scans.append(str(folder), DAY, CODE, rows)


def _run(tmp_path, scan_dir, overrides) -> tuple[dict, str]:
    store = DataStore(str(tmp_path / "bars"))
    fetch.generate(store, ["AAA", "BBB", "CCC", "DDD"], 1, DAY, seed=5, say=lambda _: None)
    label, start, end = runner.windows(store, DAY, DAY, (time(9, 25), time(16, 5)), False)[0]
    out = tmp_path / "out"
    result = runner.run_window(
        {
            "algo": "orb",
            "data_dir": store.root,
            "scans_dir": str(scan_dir),
            "label": label,
            "start": start,
            "end": end,
            "out_dir": str(out),
            "overrides": overrides,
        }
    )
    return result, (out / "algo.log").read_text()


def test_orb_trades_only_the_scans_names_from_0946(tmp_path):
    folder = tmp_path / "scans"
    _snapshot(folder, "09:40", 16, ["CCC"])
    _snapshot(folder, "09:45", 15, ["BBB", "DDD", "AAA"])
    result, log = _run(
        tmp_path,
        folder,
        {"UNIVERSE_SCAN": CODE, "UNIVERSE_TOP": 2, "SYMBOLS": ["AAA"], "VOLUME_MULT": 0.0},
    )
    assert result["error"] is None
    assert "universe from SCAN_stVolumeVsAvg5min_DESC: BBB,DDD" in log  # the 09:45 list, top 2
    first = re.search(r"(\d\d:\d\d):\d\d.*universe from", log)
    assert first and first.group(1) == "09:46"
    assert not re.search(r"\[(AAA|CCC)\]", log)  # SYMBOLS and the 09:40 list are ignored
    traded = {t["symbol"] for t in result["trades"] + result["open"]}
    assert traded and traded <= {"BBB", "DDD"}


def test_no_recording_means_no_trades(tmp_path):
    result, log = _run(tmp_path, tmp_path / "none", {"UNIVERSE_SCAN": CODE, "VOLUME_MULT": 0.0})
    assert result["error"] is None
    assert result["trades"] == [] and result["open"] == []
    assert "universe from" not in log


def test_fixed_list_is_unchanged_by_default(tmp_path):
    result, log = _run(tmp_path, tmp_path / "none", {"SYMBOLS": ["AAA"]})
    assert result["error"] is None
    assert "universe from" not in log and "symbols=AAA" in log


def test_live_scan_asks_what_the_recorder_recorded():
    import opening_range_breakout_algo as orb

    job = next(j for j in scans.JOBS if j.code == CODE)
    assert job.params == orb.UNIVERSE_PARAMS  # else live and backtest see different lists
