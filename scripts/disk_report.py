#!/usr/bin/env python3
"""Disk use of the platform's data, by tier, against the free space, with a days-until-full estimate.

Usage: scripts/disk_report.py [--min-free-gb 10] [--days 10]
Exit status 1 when free space is below ``--min-free-gb`` or the estimate is under 30 days.

The estimate uses the average daily growth of the recorded tick days over the newest ``--days``
day folders (a day folder as written, CSV, is the worst case; converted days are far smaller, so
it is a ceiling) plus the other recordings' growth if their folders carry dates. It is a rough
guide for when to move or prune data, nothing more.
"""

import argparse
import contextlib
import os
import shutil
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def folder_size(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            with contextlib.suppress(OSError):
                total += os.path.getsize(os.path.join(root, f))
    return total


def daily_growth(roots: list[str], days: int) -> float:
    """Average bytes added per recorded day, from the newest ``days`` dated folders of ``roots``."""
    sizes = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        dated = []
        for name in os.listdir(root):
            try:
                date.fromisoformat(name)
            except ValueError:
                continue
            if os.path.isdir(os.path.join(root, name)):
                dated.append(name)
        for name in sorted(dated)[-days:]:
            sizes.append((name, folder_size(os.path.join(root, name))))
    per_day: dict[str, int] = {}
    for name, size in sizes:
        per_day[name] = per_day.get(name, 0) + size
    return sum(per_day.values()) / len(per_day) if per_day else 0.0


def days_left(free_bytes: float, growth: float) -> float | None:
    return free_bytes / growth if growth > 0 else None


def main() -> int:
    from backtest import datasets

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--min-free-gb", type=float, default=10.0)
    ap.add_argument("--days", type=int, default=10)
    args = ap.parse_args()
    backend = os.path.join(ROOT, "backend")
    rows = datasets.scan(backend)
    by_tier: dict[str, int] = {}
    for r in rows:
        tier = r["entry"].tier if r["entry"] else "unclassified"
        by_tier[tier] = by_tier.get(tier, 0) + r["bytes"]
    print("data by tier:")
    for tier, size in sorted(by_tier.items(), key=lambda kv: -kv[1]):
        print(f"  {tier:13s} {size / 1e9:8.2f} GB")
    big = sorted(rows, key=lambda r: -r["bytes"])[:5]
    print(
        "largest items: "
        + ", ".join(f"{r['path'].split('/')[-1]} {r['bytes'] / 1e9:.2f} GB" for r in big)
    )
    free = shutil.disk_usage(ROOT).free
    growth = daily_growth(
        [
            os.path.join(backend, "backtest", "data", d)
            for d in ("ticks", "book", "quotes", "scans")
        ],
        args.days,
    )
    left = days_left(free, growth)
    print(
        f"\nfree: {free / 1e9:.1f} GB; recorded data grows {growth / 1e6:,.0f} MB per recorded day"
    )
    print(
        "days until the disk is full at that rate: "
        + (f"{left:,.0f}" if left else "no growth measured yet")
    )
    bad = free / 1e9 < args.min_free_gb or (left is not None and left < 30)
    print("WARN: low disk space, move or prune data (docs/data.md)" if bad else "OK")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
