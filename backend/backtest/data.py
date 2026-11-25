"""Bar storage for backtests.

    <root>/1min/<SYMBOL>.csv     1-minute bars (date,open,high,low,close,volume)
    <root>/1min_bidask/<SYMBOL>.csv  real quotes (optional; open = the minute's average
                                 bid, close = its average ask: the simulator's spread)
    <root>/1day/<SYMBOL>.csv     daily bars (optional; for algos that look back months)
    <root>/contracts.json        symbol -> /market/contract facts (optional)
    <root>/scanner/<date>.json   the real scanner list saved that day (optional)
    <root>/splits.json           symbol -> [[ex-date, new shares per old], ...] (optional)

``date`` is what the backend's /market/history returns: an ISO datetime with
its UTC offset for intraday bars, a plain date for daily bars.

IB adjusts past bars for every later split, so a name that reverse-split since
(SOXS: 1-for-20 and 1-for-10 in 2026) reads at hundreds of times the price it
traded at: whole-share sizes, per-share fees and tick-sized spreads are all
wrong. ``splits.json`` (``{"SOXS": [["2026-03-05", 0.05], ["2026-07-15", 0.1]]}``)
undoes the splits that came after a symbol's last 1-minute bar (last daily bar
if it has none): one constant factor for all its bars. A split inside the data
stays adjusted, so prices never jump under an open position.
"""

import csv
import json
import math
import os
from bisect import bisect_left, bisect_right
from datetime import date, datetime
from typing import NamedTuple

from app.core.market_calendar import NY

FIELDS = ["date", "open", "high", "low", "close", "volume"]


class Bar(NamedTuple):
    ts: float  # epoch seconds of the bar's start (daily bars: midnight New York)
    open: float
    high: float
    low: float
    close: float
    volume: float


def _epoch(text: str) -> float:
    when = datetime.fromisoformat(text)
    if when.tzinfo is None:
        when = when.replace(tzinfo=NY)
    return when.timestamp()


def parse_bars(rows: list[dict]) -> list[Bar]:
    """Backend bar dicts -> sorted, de-duplicated Bars; unusable rows dropped."""
    bars: dict[float, Bar] = {}
    for row in rows:
        try:
            bar = Bar(
                _epoch(str(row["date"])),
                float(row["open"]),
                float(row["high"]),
                float(row["low"]),
                float(row["close"]),
                max(0.0, float(row["volume"] or 0)),
            )
        except KeyError, TypeError, ValueError:
            continue
        if min(bar.open, bar.high, bar.low, bar.close) > 0:
            bars[bar.ts] = bar
    return [bars[ts] for ts in sorted(bars)]


def bar_row(bar: Bar, daily: bool = False) -> dict:
    """A Bar as the backend's /market/history row."""
    when = datetime.fromtimestamp(bar.ts, NY)
    return {
        "date": str(when.date()) if daily else str(when),
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
    }


def ny_date(ts: float) -> date:
    return datetime.fromtimestamp(ts, NY).date()


class DataStore:
    def __init__(self, root: str) -> None:
        self.root = root
        self._raw: dict[tuple[str, str], list[Bar]] = {}
        self._bars: dict[tuple[str, str], list[Bar]] = {}
        self._ts: dict[tuple[str, str], list[float]] = {}
        self._contracts: dict | None = None
        self._splits: dict | None = None

    def _path(self, kind: str, symbol: str) -> str:
        return os.path.join(self.root, kind, f"{symbol}.csv")

    def symbols(self, kind: str = "1min") -> list[str]:
        folder = os.path.join(self.root, kind)
        if not os.path.isdir(folder):
            return []
        return sorted(f[:-4] for f in os.listdir(folder) if f.endswith(".csv"))

    def _raw_bars(self, symbol: str, kind: str) -> list[Bar]:
        """The file's bars as IB sent them: what ``save`` merges into."""
        key = (symbol, kind)
        if key not in self._raw:
            try:
                with open(self._path(kind, symbol), newline="") as f:
                    self._raw[key] = parse_bars(list(csv.DictReader(f)))
            except OSError:
                self._raw[key] = []
        return self._raw[key]

    def bars(self, symbol: str, kind: str = "1min") -> list[Bar]:
        """The symbol's bars on the scale it traded at (see ``splits.json``)."""
        key = (symbol, kind)
        if key not in self._bars:
            self._bars[key] = self._unsplit(symbol, self._raw_bars(symbol, kind))
            self._ts[key] = [b.ts for b in self._bars[key]]
        return self._bars[key]

    def splits(self, symbol: str) -> list[tuple[str, float]]:
        """``splits.json``'s ``(ex-date, new shares per old share)`` rows."""
        if self._splits is None:
            try:
                with open(os.path.join(self.root, "splits.json")) as f:
                    self._splits = json.load(f)
            except OSError:
                self._splits = {}
        return [(str(day), float(ratio)) for day, ratio in self._splits.get(symbol, [])]

    def _unsplit(self, symbol: str, bars: list[Bar]) -> list[Bar]:
        splits = self.splits(symbol)
        if not splits or not bars:
            return bars
        # Every series of a symbol shares the 1-minute data's scale.
        last = str(ny_date((self._raw_bars(symbol, "1min") or bars)[-1].ts))
        factor = math.prod(ratio for day, ratio in splits if day > last)
        if factor == 1:
            return bars
        return [
            Bar(b.ts, *(round(p * factor, 4) for p in b[1:5]), round(b.volume / factor, 2))
            for b in bars
        ]

    def between(self, symbol: str, start: float, end: float, kind: str = "1min") -> list[Bar]:
        """Bars with start <= ts < end."""
        bars = self.bars(symbol, kind)
        ts = self._ts[(symbol, kind)]
        return bars[bisect_left(ts, start) : bisect_left(ts, end)]

    def before(self, symbol: str, end: float, kind: str = "1min") -> list[Bar]:
        """Bars with ts < end."""
        bars = self.bars(symbol, kind)
        return bars[: bisect_left(self._ts[(symbol, kind)], end)]

    def last_before(self, symbol: str, ts: float) -> Bar | None:
        """The latest 1-minute bar starting at or before ``ts``."""
        bars = self.bars(symbol)
        i = bisect_right(self._ts[(symbol, "1min")], ts)
        return bars[i - 1] if i else None

    def save(self, symbol: str, rows: list[dict], kind: str = "1min") -> int:
        """Merge backend bar rows into the symbol's file; returns its bar count."""
        daily = kind == "1day"
        merged = {b.ts: b for b in self._raw_bars(symbol, kind)}
        merged.update({b.ts: b for b in parse_bars(rows)})
        bars = [merged[ts] for ts in sorted(merged)]
        path = self._path(kind, symbol)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(f"{path}.tmp", "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(bar_row(b, daily) for b in bars)
        os.replace(f"{path}.tmp", path)
        self._raw[(symbol, kind)] = bars
        for k in ("1min", "1day", "1min_bidask"):  # the scale may follow from the new last bar
            self._bars.pop((symbol, k), None)
            self._ts.pop((symbol, k), None)
        return len(bars)

    def days(self, symbols: list[str] | None = None) -> list[date]:
        """Dates with 1-minute bars for any of ``symbols`` (default: all)."""
        found: set[date] = set()
        for symbol in symbols or self.symbols():
            found.update(ny_date(b.ts) for b in self.bars(symbol))
        return sorted(found)

    # --- optional facts saved by `fetch` ---

    def _json(self, *parts: str):
        try:
            with open(os.path.join(self.root, *parts)) as f:
                return json.load(f)
        except OSError, ValueError:
            return None

    def write_json(self, value, *parts: str) -> None:
        path = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(value, f, indent=1, sort_keys=True)

    def contract(self, symbol: str) -> dict:
        if self._contracts is None:
            self._contracts = self._json("contracts.json") or {}
        known = self._contracts.get(symbol) or {}
        return {"symbol": symbol, "stockType": "COMMON", "primaryExchange": "NASDAQ"} | known

    def scanner(self, day: date) -> list[str] | None:
        """The scanner list saved on ``day``, or None when none was saved."""
        saved = self._json("scanner", f"{day}.json")
        return list(saved) if isinstance(saved, list) else None
