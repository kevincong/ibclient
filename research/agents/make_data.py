#!/usr/bin/env python3
"""The researchers' copy of the recordings: the most active stocks of each day with their bars, and nothing after LAST_DAY.

Usage (repo root, where the data is):  python research/agents/make_data.py OUT_DIR LAST_DAY [--data backend/backtest/data] [--fees FILE ...]

OUT_DIR must not exist. It gets scans/<day>/TOP_TRADE_RATE.parquet (every minute's 50 names), book/ and book_ttr/ (Level 2
books of a few names), bars/{1min,1min_bidask,1day}/<SYMBOL>.parquet (every name on a list, and index and sector ETFs),
fees.json ({symbol: {day: borrow rate a year}}, from --fees: lines of {"symbol", "days", "rate"}) and manifest.json. Every file is read back: a row after LAST_DAY is an error and removes the copy."""

import argparse
import json
import shutil
import sys
from datetime import date
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.parquet as pq

SCAN = "TOP_TRADE_RATE.parquet"
REFERENCE = [
    "SPY",
    "QQQ",
    "IWM",
    "DIA",
    "XLK",
    "XLF",
    "XLE",
    "XLV",
    "XLY",
    "XLP",
    "XLU",
    "XLB",
    "XLI",
    "XLC",
    "XLRE",
    "SMH",
    "SOXX",
    "XBI",
    "KRE",
]
BARS = ("1min", "1min_bidask", "1day")


def cut(src: Path, dst: Path, last: str) -> int:
    """Rows of ``src`` up to and including ``last``; how many. No file for none."""
    table = pq.read_table(src)
    table = table.filter(pc.less_equal(pc.utf8_slice_codeunits(table["date"], 0, 10), last))
    if table.num_rows:
        dst.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, dst, compression="zstd")
    return table.num_rows


def newest(out: Path) -> str:
    """The latest day anywhere in the copy."""
    days = [p.name for p in out.glob("*/20*") if p.is_dir()]
    for path in out.glob("bars/*/*.parquet"):
        days.append(pc.max(pq.read_table(path, columns=["date"])["date"]).as_py()[:10])
    return max(days, default="")


def borrow(files: list[Path], names: set[str], last: str) -> dict:
    """{symbol: {day: rate}} up to and including ``last``."""
    out: dict[str, dict[str, float]] = {}
    for path in files:
        for line in path.read_text().splitlines():
            row = json.loads(line)
            if row["symbol"] in names:
                rates = zip(row["days"], row["rate"], strict=True)
                out.setdefault(row["symbol"], {}).update({d: r for d, r in rates if d <= last})
    return out


def build(data: Path, out: Path, last: str, fees: list[Path] | None = None) -> dict:
    date.fromisoformat(last)
    if out.exists():
        sys.exit(f"{out} exists already")
    days = sorted(p.parent.name for p in data.glob(f"scans/20*/{SCAN}") if p.parent.name <= last)
    if not days:
        sys.exit(f"no {SCAN} recording up to {last}")
    names = set(REFERENCE)
    for day in days:
        (out / "scans" / day).mkdir(parents=True)
        shutil.copy2(data / "scans" / day / SCAN, out / "scans" / day / SCAN)
        rows = pq.read_table(data / "scans" / day / SCAN, columns=["rank", "symbol"]).to_pylist()
        names |= {r["symbol"] for r in rows if int(r["rank"]) >= 0}
    for kind in ("book", "book_ttr"):
        for folder in sorted((data / kind).glob("20*")):
            if days[0] <= folder.name <= last:
                shutil.copytree(folder, out / kind / folder.name)
    missing = []
    for name in sorted(names):
        for kind in BARS:
            src = data / "scans_bars" / kind / f"{name}.parquet"
            if not src.is_file() or not cut(src, out / "bars" / kind / f"{name}.parquet", last):
                missing.append(f"{kind}/{name}")
    if newest(out) > last:
        shutil.rmtree(out)
        sys.exit(f"a row after {last} got into the copy: removed")
    rates = borrow(fees or [], names, last)
    (out / "fees.json").write_text(json.dumps(rates))
    manifest = {"last_day": last, "days": days, "names": len(names), "missing": missing}
    manifest["with_borrow_rate"] = sum(bool(r) for r in rates.values())
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    return manifest


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("last_day")
    ap.add_argument("--data", type=Path, default=Path("backend/backtest/data"))
    ap.add_argument("--fees", type=Path, nargs="*", default=[])
    args = ap.parse_args()
    m = build(args.data, args.out, args.last_day, args.fees)
    print(
        f"{len(m['days'])} days {m['days'][0]}..{m['days'][-1]}, {m['names']} names, {len(m['missing'])} bar files missing"
    )


if __name__ == "__main__":
    main()
