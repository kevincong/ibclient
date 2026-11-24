"""Gap continuation with its universe from recorded IB gap scans, end to end
in the backtester."""

import re
from datetime import date, datetime, time

from backtest import fetch, runner, scans
from backtest.data import DataStore

from app.core.market_calendar import NY

DAY = date(2026, 11, 24)
UP, DOWN = "HIGH_OPEN_GAP", "LOW_OPEN_GAP"
NAMES = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]


def _snapshot(folder, code: str, slot: str, symbols: list[str]) -> None:
    h, m = map(int, slot.split(":"))
    ts = datetime(DAY.year, DAY.month, DAY.day, h, m, 20, tzinfo=NY).timestamp()
    stamp = {"ts": ts, "ny": "", "slot": slot}
    rows = [{**stamp, "rank": i, "symbol": s} for i, s in enumerate(symbols)]
    scans.append(str(folder), DAY, code, rows or [{**stamp, "rank": -1, "symbol": ""}])


def _run(tmp_path, scan_dir, overrides) -> tuple[dict, str]:
    store = DataStore(str(tmp_path / "bars"))
    fetch.generate(store, NAMES, 6, DAY, seed=5, say=lambda _: None)
    label, start, end = runner.windows(store, DAY, DAY, (time(9, 25), time(16, 5)), False)[0]
    out = tmp_path / "out"
    result = runner.run_window(
        {
            "algo": "gap_continuation",
            "data_dir": store.root,
            "scans_dir": str(scan_dir),
            "label": label,
            "start": start,
            "end": end,
            "out_dir": str(out),
            "overrides": {"MIN_GAP_PCT": 0.0, "MIN_PRICE": 0.0, **overrides},
        }
    )
    return result, (out / "algo.log").read_text()


def test_trades_only_the_gap_lists_names(tmp_path):
    folder = tmp_path / "scans"
    _snapshot(folder, UP, "09:31", ["FFF"])
    _snapshot(folder, UP, "09:46", ["BBB", "AAA", "EEE"])  # what the 10:00 pass sees
    _snapshot(folder, DOWN, "09:46", ["DDD"])
    _snapshot(folder, UP, "10:01", ["CCC"])  # recorded after the pass: unseen
    result, log = _run(
        tmp_path,
        folder,
        {"UNIVERSE_SCANS": f"{UP},{DOWN}", "UNIVERSE_TOP": 2, "TOP_N": 5},  # as --set gives it
    )
    assert result["error"] is None
    assert "universe=top 2 of HIGH_OPEN_GAP,LOW_OPEN_GAP" in log
    traded = {t["symbol"] for t in result["trades"] + result["open"]}
    assert traded and traded <= {"BBB", "AAA", "DDD"}  # each list's top 2, at 10:00
    assert not re.search(r"\b(CCC|EEE|FFF) [+-]\d", log)  # never ranked


def test_a_missing_list_means_no_trades(tmp_path):
    folder = tmp_path / "scans"
    _snapshot(folder, UP, "09:46", ["AAA", "BBB"])  # LOW_OPEN_GAP never recorded
    result, _ = _run(tmp_path, folder, {"UNIVERSE_SCANS": [UP, DOWN]})
    assert result["error"] is None
    assert result["trades"] == [] and result["open"] == []


def test_an_empty_list_is_a_real_answer(tmp_path):
    folder = tmp_path / "scans"
    _snapshot(folder, UP, "09:46", ["AAA"])
    _snapshot(folder, DOWN, "09:46", [])  # scanned, nothing gapped down
    result, _ = _run(tmp_path, folder, {"UNIVERSE_SCANS": [UP, DOWN]})
    assert result["error"] is None
    assert {t["symbol"] for t in result["trades"] + result["open"]} == {"AAA"}


def test_live_scans_ask_what_the_recorder_recorded():
    import gap_continuation_algo as gap

    for code in (UP, DOWN):
        job = next(j for j in scans.JOBS if j.code == code)
        assert job.params == gap.UNIVERSE_PARAMS  # else live and backtest see different lists
