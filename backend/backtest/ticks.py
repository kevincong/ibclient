"""Recorded tick-by-tick quotes and trades.

``algo/utils/tick_recorder.py`` polls ``/market/ticks`` for a couple of symbols
and appends every quote change and every print to
``backtest/data/ticks/<NY date>/<SYMBOL>_quotes.csv`` / ``_trades.csv``. Times
are IB's tick timestamps (epoch seconds, millisecond resolution for the
quotes; whole seconds for prints that IB stamps that way). A SPY day is a few hundred MB
as text, so ``compress`` (run by ``scripts/after_close.sh``) gzips finished days; ``read`` opens
either form.
"""

import csv
import gzip
import os
import shutil
from datetime import date, datetime

from app.core.market_calendar import NY

from . import DATA_DIR

TICK_DIR = os.path.join(DATA_DIR, "ticks")
QUOTE_FIELDS = ["ts", "bid", "ask", "bid_size", "ask_size"]
TRADE_FIELDS = ["ts", "price", "size", "exchange", "conditions", "unreported", "past_limit"]


def path(root: str, day, symbol: str, kind: str) -> str:
    return os.path.join(root, str(day), f"{symbol}_{kind}.csv")


def read(day, symbol: str, kind: str, root: str = TICK_DIR) -> list[dict]:
    """Rows as floats (``exchange`` / ``conditions`` stay text), oldest first;
    a torn last line is skipped."""
    fields = QUOTE_FIELDS if kind == "quotes" else TRADE_FIELDS
    text = {"exchange", "conditions"}
    out = []
    p = path(root, day, symbol, kind)
    opener = open
    if not os.path.exists(p) and os.path.exists(p + ".gz"):
        p, opener = p + ".gz", gzip.open
    try:
        with opener(p, "rt", newline="") as f:
            for row in csv.DictReader(f):
                try:
                    out.append({k: (row[k] if k in text else float(row[k])) for k in fields})
                except TypeError, ValueError, KeyError:
                    continue
    except FileNotFoundError, EOFError, gzip.BadGzipFile:
        return out
    return out


def compress(root: str = TICK_DIR, before: date | None = None) -> int:
    """Gzip the CSVs of every day folder dated before ``before`` (default
    today, New York): about 4-5x smaller, and ``read`` opens either form. The
    recorder only appends to the current day, so a past day is closed. Returns
    the number of files compressed; a file already compressed is left alone."""
    if before is None:
        before = datetime.now(NY).date()
    done = 0
    for day in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        try:
            if date.fromisoformat(day) >= before:
                continue
        except ValueError:
            continue
        folder = os.path.join(root, day)
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".csv"):
                continue
            src, tmp = os.path.join(folder, name), os.path.join(folder, name + ".gz.tmp")
            with open(src, "rb") as fi, gzip.open(tmp, "wb", compresslevel=6) as fo:
                shutil.copyfileobj(fi, fo)
            os.replace(tmp, src + ".gz")  # complete or absent, never half a file
            os.remove(src)
            done += 1
    return done
