"""Recorded Level 2 books: the file format shared by the recorder
(``algo/utils/book_recorder.py``) and the edge measurement (``edge.py``).

One CSV per symbol and day, ``data/book/<YYYY-MM-DD>/<SYMBOL>.csv``:

    ts         epoch seconds of the read
    bid, ask   the touch
    imbalance  depth-weighted book imbalance (utils.indicators.book_imbalance);
               empty on a quote-only row
    bids, asks the book, best first, as ``price:size|price:size`` with one
               entry per price (sizes summed across exchanges); empty on a
               quote-only row

Quote-only rows are the price track kept for a while after a symbol's depth
turn ends, so the reads at the end of the turn still have a "what happened
next".
"""

import csv
import os
from datetime import date
from typing import NamedTuple

from . import DATA_DIR

BOOK_DIR = os.path.join(DATA_DIR, "book")
TTR_BOOK_DIR = os.path.join(DATA_DIR, "book_ttr")  # what top trade rate itself read
OFI_BOOK_DIR = os.path.join(DATA_DIR, "book_ofi")  # what order flow imbalance itself read
FIELDS = ["ts", "bid", "ask", "imbalance", "bids", "asks"]
Level = tuple[float, float]  # price, size


class BookRow(NamedTuple):
    ts: float
    bid: float
    ask: float
    imbalance: float | None  # None: a quote-only row
    bids: list[Level]
    asks: list[Level]

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2


def merge_levels(rows: list[dict], bids: bool, levels: int) -> list[Level]:
    """The best ``levels`` prices of one side with their sizes summed (SMART
    depth repeats a price per exchange), best first."""
    sizes: dict[float, float] = {}
    for row in rows or []:
        price, size = row.get("price"), row.get("size")
        if price and size and price > 0 and size > 0:
            sizes[price] = sizes.get(price, 0.0) + size
    return [(p, sizes[p]) for p in sorted(sizes, reverse=bids)[:levels]]


def pack(levels: list[Level]) -> str:
    return "|".join(f"{price:g}:{size:g}" for price, size in levels)


def unpack(text: str) -> list[Level]:
    out = []
    for part in text.split("|") if text else []:
        price, _, size = part.partition(":")
        out.append((float(price), float(size)))
    return out


def _ends_with_newline(path: str) -> bool:
    with open(path, "rb") as f:
        f.seek(-1, os.SEEK_END)
        return f.read(1) == b"\n"


class BookWriter:
    """Appends rows to the per-symbol files of a day, keeping them open."""

    def __init__(self, root: str = BOOK_DIR) -> None:
        self.root = root
        self.rows = 0
        self._files: dict[tuple[str, str], tuple[object, csv.DictWriter]] = {}

    def write(
        self,
        day: date,
        symbol: str,
        ts: float,
        bid: float,
        ask: float,
        imbalance: float | None = None,
        bids: list[Level] | None = None,
        asks: list[Level] | None = None,
    ) -> None:
        key = (str(day), symbol)
        if key not in self._files:
            for old in [k for k in self._files if k[0] != key[0]]:  # yesterday's files
                self._files.pop(old)[0].close()
            folder = os.path.join(self.root, key[0])
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"{symbol}.csv")
            new = not os.path.exists(path) or os.path.getsize(path) == 0
            torn = not new and not _ends_with_newline(path)  # an earlier run died mid-line
            f = open(path, "a", newline="", buffering=1)  # noqa: SIM115 - kept open for the run
            if torn:
                f.write("\n")
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            if new:
                writer.writeheader()
            self._files[key] = (f, writer)
        self._files[key][1].writerow(
            {
                "ts": f"{ts:.3f}",
                "bid": f"{bid:g}",
                "ask": f"{ask:g}",
                "imbalance": "" if imbalance is None else f"{imbalance:.4f}",
                "bids": pack(bids or []),
                "asks": pack(asks or []),
            }
        )
        self.rows += 1

    def close(self) -> None:
        for f, _ in self._files.values():
            f.close()
        self._files.clear()


def recorded(root: str = BOOK_DIR) -> list[tuple[date, str]]:
    """Every (day, symbol) with a recording, oldest day first."""
    out = []
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        try:
            day = date.fromisoformat(name)
        except ValueError:
            continue
        for file in sorted(os.listdir(os.path.join(root, name))):
            if file.endswith(".csv"):
                out.append((day, file[:-4]))
    return out


def read(day: date, symbol: str, root: str = BOOK_DIR) -> list[BookRow]:
    """A symbol's rows for a day in time order; rows that can't be parsed or
    have no two-sided, uncrossed touch are dropped."""
    rows = []
    try:
        with open(os.path.join(root, str(day), f"{symbol}.csv"), newline="") as f:
            for raw in csv.DictReader(f):
                try:
                    bid, ask = float(raw["bid"]), float(raw["ask"])
                    if bid <= 0 or ask <= bid:
                        continue
                    rows.append(
                        BookRow(
                            float(raw["ts"]),
                            bid,
                            ask,
                            float(raw["imbalance"]) if raw.get("imbalance") else None,
                            unpack(raw.get("bids") or ""),
                            unpack(raw.get("asks") or ""),
                        )
                    )
                except KeyError, TypeError, ValueError:
                    continue  # a line cut short by a crash
    except OSError:
        return []
    rows.sort(key=lambda r: r.ts)
    return rows
