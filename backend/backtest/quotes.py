"""Recorded top-of-book quotes, and the simulator's spread next to them.

``algo/utils/quote_recorder.py`` polls ``/market/quote`` for a few symbols
around the clock and appends one row per symbol per poll to
``backtest/data/quotes/<NY date>/<SYMBOL>.csv``. The simulator's spread model
(``synth.DaySeries``) was fitted on regular-hours books only; these recordings
are what it can be checked against before and after the session, and
overnight, where nothing else is recorded.

``compare`` reduces both to the median and 90th-percentile quoted spread, in
basis points of the mid, per New York time window. The simulated side uses
every bar day in the data folder (or the chosen days), sampled every
``SAMPLE_SECONDS`` like the recorder; the recorded side uses live quotes
only. IB has no 1-minute bars between 20:00 and 04:00, so the overnight
window has no simulated side: the backtester can't simulate that session.
"""

import csv
import glob
import json
import os
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime

from app.core.market_calendar import NY

from . import DATA_DIR
from .data import DataStore, ny_date
from .synth import DaySeries, SimParams

QUOTE_DIR = os.path.join(DATA_DIR, "quotes")
FIELDS = ["ts", "ny", "session", "bid", "ask", "last", "spread_pct", "data_type", "live"]
SAMPLE_SECONDS = 5
# (label, start, end), New York time; overnight wraps midnight
WINDOWS = [
    ("overnight", "20:00", "04:00"),
    ("pre 04-07", "04:00", "07:00"),
    ("pre 07-09:30", "07:00", "09:30"),
    ("regular", "09:30", "16:00"),
    ("after 16-20", "16:00", "20:00"),
]
MIN_QUOTES = 30  # per symbol and window, or the cell is left out


@dataclass
class Quote:
    ts: float
    bid: float
    ask: float

    @property
    def spread_bps(self) -> float:
        return (self.ask - self.bid) / ((self.ask + self.bid) / 2) * 1e4


def window(hhmm: str) -> str | None:
    for label, start, end in WINDOWS:
        if (start <= hhmm < end) if start < end else (hhmm >= start or hhmm < end):
            return label
    return None


def _hhmm(ts: float) -> str:
    return datetime.fromtimestamp(ts, NY).strftime("%H:%M")


def recorded(root: str = QUOTE_DIR) -> list[tuple[date, str]]:
    """(day, symbol) of every recording, oldest first."""
    out = []
    for path in sorted(glob.glob(os.path.join(root, "*", "*.csv"))):
        try:
            day = date.fromisoformat(os.path.basename(os.path.dirname(path)))
        except ValueError:
            continue
        out.append((day, os.path.basename(path)[:-4]))
    return out


def outages(root: str = QUOTE_DIR) -> list[tuple[float, float]]:
    """``outages.json`` beside the recordings: ``[[start, end], ...]`` (ISO
    times with offset), stretches whose rows are not market data whatever they
    say. 2026-11-24 13:05-18:06 is one: TWS was cut off from IB and one quote was
    recorded as live for five hours (quotes say so themselves since)."""
    try:
        with open(os.path.join(root, "outages.json")) as f:
            rows = json.load(f)
    except FileNotFoundError:
        return []
    return [tuple(datetime.fromisoformat(t).timestamp() for t in row) for row in rows]


def read(day: date, symbol: str, root: str = QUOTE_DIR) -> list[Quote]:
    """Live, two-sided, uncrossed quotes of one recording, in time order.

    Rows the recorder couldn't fill (backend down, no prices, delayed data),
    rows inside a known outage (``outages``) and a torn last line are skipped."""
    path = os.path.join(root, str(day), f"{symbol}.csv")
    dead = outages(root)
    out = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            try:
                if row.get("live") != "True":
                    continue
                q = Quote(float(row["ts"]), float(row["bid"]), float(row["ask"]))
            except TypeError, ValueError:
                continue
            if 0 < q.bid < q.ask and not any(a <= q.ts <= b for a, b in dead):
                out.append(q)
    out.sort(key=lambda q: q.ts)
    return out


def simulated(store: DataStore, symbol: str, days: set[date] | None, params: SimParams):
    """The simulator's quoted spread (bp) per window, every SAMPLE_SECONDS."""
    by_day = defaultdict(list)
    for bar in store.bars(symbol):
        day = ny_date(bar.ts)
        if days is None or day in days:
            by_day[day].append(bar)
    out = defaultdict(list)
    for day in sorted(by_day):
        series = DaySeries(symbol, by_day[day], params)
        for i in range(0, series.n, SAMPLE_SECONDS):
            bid, ask = series.bid[i], series.ask[i]
            label = window(_hhmm(series.t0 + i))
            if label and 0 < bid < ask:
                out[label].append((ask - bid) / ((ask + bid) / 2) * 1e4)
    return out, sorted(by_day)


def _stats(values: list[float]) -> dict | None:
    if len(values) < MIN_QUOTES:
        return None
    values = sorted(values)
    return {
        "median": statistics.median(values),
        "p90": values[min(len(values) - 1, int(0.9 * len(values)))],
        "n": len(values),
    }


def compare(
    quote_dir: str,
    data_dir: str,
    quote_days: list[date] | None = None,
    sim_days: list[date] | None = None,
    params: SimParams | None = None,
) -> dict:
    """Recorded vs simulated spread per symbol and window.

    ``quote_days`` picks recordings (default: all). ``sim_days`` picks bar
    days (default: all in ``data_dir``); passing the recorded days compares
    like for like once their bars are fetched."""
    params = params or SimParams()
    store = DataStore(data_dir)
    have_bars = set(store.symbols())
    wanted = set(quote_days) if quote_days else None
    real: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    real_days: dict[str, set] = defaultdict(set)
    for day, symbol in recorded(quote_dir):
        if wanted is not None and day not in wanted:
            continue
        for q in read(day, symbol, quote_dir):
            label = window(_hhmm(q.ts))
            if label:
                real[symbol][label].append(q.spread_bps)
                real_days[symbol].add(day)
    rows = []
    for symbol in sorted(real):
        sim, used = (
            simulated(store, symbol, set(sim_days) if sim_days else None, params)
            if symbol in have_bars
            else ({}, [])
        )
        cells = {}
        for label, _, _ in WINDOWS:
            r, s = _stats(real[symbol].get(label, [])), _stats(sim.get(label, []))
            if r or s:
                ratio = r["median"] / s["median"] if r and s and s["median"] > 0 else None
                cells[label] = {"real": r, "sim": s, "ratio": ratio}
        rows.append(
            {
                "symbol": symbol,
                "quote_days": sorted(real_days[symbol]),
                "sim_days": [used[0], used[-1], len(used)] if used else None,
                "windows": cells,
            }
        )
    return {"rows": rows, "windows": [w[0] for w in WINDOWS]}


def format_report(result: dict) -> str:
    if not result["rows"]:
        return "no recorded quotes"
    lines = [
        "Quoted spread, bp of the mid: median (p90), recorded vs simulated; ratio = real/sim median",
        "",
    ]
    for row in result["rows"]:
        days = row["quote_days"]
        sim = row["sim_days"]
        lines.append(
            f"{row['symbol']}: recorded {days[0]}..{days[-1]} ({len(days)} d); "
            + (f"simulated {sim[0]}..{sim[1]} ({sim[2]} d)" if sim else "no bars to simulate")
        )
        for label in result["windows"]:
            cell = row["windows"].get(label)
            if not cell:
                continue

            def fmt(s):
                return f"{s['median']:6.1f} ({s['p90']:6.1f})" if s else f"{'-':>6} {'':8}"

            ratio = f"x{cell['ratio']:.1f}" if cell["ratio"] is not None else ""
            n = cell["real"]["n"] if cell["real"] else 0
            lines.append(
                f"  {label:<13} real {fmt(cell['real'])}  sim {fmt(cell['sim'])}  {ratio:>6}  n={n}"
            )
    return "\n".join(lines)
