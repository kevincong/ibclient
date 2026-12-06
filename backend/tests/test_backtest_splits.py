"""Split-adjusted history put back on its traded scale, and the sizing numbers
that show when it wasn't."""

import csv
import json
from datetime import datetime, timedelta

import pytest
from backtest import columnar, report
from backtest.data import FIELDS, DataStore

from app.core.market_calendar import NY


def _write(root, kind, symbol, rows):
    (root / kind).mkdir(parents=True, exist_ok=True)
    with open(root / kind / f"{symbol}.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(FIELDS)
        w.writerows(rows)
    columnar.convert_in_place(str(root / kind / f"{symbol}.csv"))  # bars are read from Parquet only


def _minute(day, price, volume=10):
    start = datetime.fromisoformat(f"{day}T09:30").replace(tzinfo=NY)
    return [str(start + timedelta(minutes=1)), price, price, price, price, volume]


def _splits(root, value):
    (root / "splits.json").write_text(json.dumps(value))


def test_later_splits_are_undone_by_one_factor(tmp_path):
    """SOXS 2025-11-18 reads 872 in IB's history; it traded at 4.36."""
    _write(tmp_path, "1min", "SOXS", [_minute("2024-11-19", 4810), _minute("2025-11-18", 872)])
    _write(
        tmp_path,
        "1day",
        "SOXS",
        [["2025-11-18", 872, 872, 872, 872, 5], ["2026-11-23", 50, 50, 50, 50, 5]],
    )
    _write(tmp_path, "1min", "SOXL", [_minute("2025-11-18", 34.34)])
    _splits(tmp_path, {"SOXS": [["2026-03-05", 0.05], ["2026-07-15", 0.1]]})
    store = DataStore(str(tmp_path))
    first, last = store.bars("SOXS")
    assert (first.close, last.close) == (24.05, 4.36)
    assert last.volume == pytest.approx(10 * 200)  # dollar volume unchanged
    # Daily bars on the minute bars' scale, not each on its own last date's.
    assert [b.close for b in store.bars("SOXS", "1day")] == [4.36, 0.25]
    assert store.bars("SOXL")[0].close == 34.34  # no splits listed


def test_daily_read_first_gives_the_same_scale(tmp_path):
    _write(tmp_path, "1min", "SOXS", [_minute("2025-11-18", 872)])
    _write(tmp_path, "1day", "SOXS", [["2026-11-23", 50, 50, 50, 50, 5]])
    _splits(tmp_path, {"SOXS": [["2026-03-05", 0.05], ["2026-07-15", 0.1]]})
    assert DataStore(str(tmp_path)).bars("SOXS", "1day")[0].close == 0.25


def test_a_split_inside_the_data_stays_adjusted(tmp_path):
    _write(tmp_path, "1min", "SOXS", [_minute("2026-03-04", 800), _minute("2026-03-06", 810)])
    _splits(tmp_path, {"SOXS": [["2026-03-05", 0.05], ["2026-07-15", 0.1]]})
    bars = DataStore(str(tmp_path)).bars("SOXS")
    assert [b.close for b in bars] == [80, 81]  # only July's, no jump on 03-05


def test_no_splits_file_changes_nothing(tmp_path):
    _write(tmp_path, "1min", "SOXS", [_minute("2025-11-18", 872)])
    assert DataStore(str(tmp_path)).bars("SOXS")[0].close == 872


def _trade(symbol, shares, price, pnl, fees=2.0):
    return {
        "symbol": symbol, "side": "long", "shares": shares, "entry_price": price, "pnl": pnl,
        "fees": fees, "minutes": 5.0, "exit_type": "LMT", "exit_time": "2026-11-23T15:00:00+00:00",
    }  # fmt: skip


def test_summary_splits_gross_from_fees_and_flags_thin_sizes():
    s = report.summarize([_trade("SOXS", 1, 900, -1.0), _trade("SOXL", 30, 30, 0.5)])
    assert s["gross_pnl"] == 3.5 and s["avg_notional"] == 900
    assert s["gross_bps"] == pytest.approx(19.44) and s["fee_bps"] == pytest.approx(22.22)
    assert s["thin_symbols"] == {"SOXS": 1}
    text = report.format_summary(s)
    assert "+19.4 bp a trade on $900; fees 22.2 bp" in text and "SOXS 1;" in text
    assert "WARNING" not in report.format_summary(report.summarize([_trade("SOXL", 30, 30, 1)]))
    assert report.summarize([])["gross_bps"] is None


def test_saving_more_bars_never_writes_rescaled_prices(tmp_path):
    _write(tmp_path, "1min", "SOXS", [_minute("2025-11-17", 800)])
    _splits(tmp_path, {"SOXS": [["2026-03-05", 0.05], ["2026-07-15", 0.1]]})
    store = DataStore(str(tmp_path))
    assert store.bars("SOXS")[0].close == 4  # read first, as fetch does
    row = dict(zip(FIELDS, _minute("2025-11-18", 872), strict=True))
    assert store.save("SOXS", [row]) == 2
    saved = columnar.dict_rows(str(tmp_path / "1min" / "SOXS.csv"))  # stored as SOXS.parquet
    assert [float(r["close"]) for r in saved] == [800, 872]
    assert [b.close for b in store.bars("SOXS")] == [4, 4.36]
    assert len(store.between("SOXS", 0, 9e12)) == 2
