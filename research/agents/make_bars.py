#!/usr/bin/env python3
"""A copy of a few symbols' bars from FIRST_DAY to LAST_DAY, for a run that improves an algo: nothing outside those days.

Usage (repo root):  python research/agents/make_bars.py OUT_DIR FIRST_DAY LAST_DAY SYMBOL ... --data backend/backtest/data/<folder>

OUT_DIR must not exist. Every folder of bars the data has (1min, 1min_bidask, 1day) is cut, read back and counted; a row
outside the days, or a symbol without 1-minute bars, is an error and removes the copy. Prices are IB's: adjusted for later splits."""

import argparse
import json
import shutil
import sys
from datetime import date
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.parquet as pq

KINDS = ("1min", "1min_bidask", "1day")


def day_of(table):
    return pc.utf8_slice_codeunits(table["date"], 0, 10)


def cut(src: Path, dst: Path, first: str, last: str) -> None:
    table = pq.read_table(src)
    days = day_of(table)
    table = table.filter(pc.and_(pc.greater_equal(days, first), pc.less_equal(days, last)))
    if table.num_rows:
        dst.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, dst, compression="zstd")


def build(data: Path, out: Path, first: str, last: str, symbols: list[str]) -> dict:
    if date.fromisoformat(first) > date.fromisoformat(last):
        sys.exit(f"{first} is after {last}")
    if out.exists():
        sys.exit(f"{out} exists already")
    counted, wrong = {}, []
    for symbol in symbols:
        for kind in KINDS:
            src, dst = (root / kind / f"{symbol}.parquet" for root in (data, out))
            if src.is_file():
                cut(src, dst, first, last)
            if not dst.is_file():
                wrong += [f"no 1-minute bars of {symbol}"] if kind == "1min" else []
                continue
            days = set(pc.unique(day_of(pq.read_table(dst, columns=["date"]))).to_pylist())
            counted[f"{kind}/{symbol}"] = len(days)
            if min(days) < first or max(days) > last:
                wrong.append(f"{kind}/{symbol}: a row outside {first}..{last}")
    if wrong:
        shutil.rmtree(out, ignore_errors=True)
        sys.exit("\n".join(["the copy was removed:", *wrong]))
    manifest = {"first_day": first, "last_day": last, "days": counted}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    return manifest


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("first_day")
    ap.add_argument("last_day")
    ap.add_argument("symbols", nargs="+")
    ap.add_argument("--data", type=Path, required=True)
    args = ap.parse_args()
    made = build(args.data, args.out, args.first_day, args.last_day, args.symbols)
    print(f"{made['first_day']}..{made['last_day']}:", made["days"])


if __name__ == "__main__":
    main()
