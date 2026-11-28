"""Recorded tick-by-tick quotes and trades.

``algo/utils/tick_recorder.py`` polls ``/market/ticks`` for a couple of symbols
and appends every quote change and every print to
``backtest/data/ticks/<NY date>/<SYMBOL>_quotes.csv`` / ``_trades.csv``. Times
are IB's tick timestamps (epoch seconds, millisecond resolution for the
quotes; whole seconds for prints that IB stamps that way).
"""

import csv
import os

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
    try:
        with open(path(root, day, symbol, kind), newline="") as f:
            for row in csv.DictReader(f):
                try:
                    out.append({k: (row[k] if k in text else float(row[k])) for k in fields})
                except TypeError, ValueError, KeyError:
                    continue
    except FileNotFoundError:
        return []
    return out
