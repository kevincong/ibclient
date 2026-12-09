"""Compare the simulator's book with recorded ones, statistic by statistic.

For every recorded symbol-day that also has 1-minute bars, the simulator's
book is read at the very seconds the live one was, and both are reduced to
what the top trade rate algo's signal depends on: how the imbalance is
spread, whether it stands on one side, how long it persists, how often the
entry signal fires, and how often the quote moves. Symbols are grouped by
whether their tick is large against their price ("tick-constrained": thick
queues a cent apart), because the two kinds of book behave differently.

Not compared: depth and the distance between levels. The depth feed shows
part of the market (its best prices are often outside the real quote on
high-priced names), so it says how the *signal* looks, not how much
liquidity an order meets.
"""

import math
import statistics
from datetime import date, datetime, time

from app.core.market_calendar import NY
from utils.indicators import book_imbalance

from .book import BOOK_DIR, read, recorded
from .data import DataStore
from .edge import MAX_GAP, WINDOW
from .synth import MarketSim, SimParams, tick_size

# per symbol-day. The Book Recorder's watches run minutes; top trade rate's (book_ttr) last ~1 min, so 200 leaves out
# most of its symbol-days (12-07: 1,097 of 1,191): pass min_reads=60 there. Real and simulated books are read at the
# same seconds, so a short series is noisier on both sides alike, not biased between them.
MIN_READS = 200
TICK_CONSTRAINED_BPS = 4.0
LAGS = (1, 5, 30)
# top trade rate's entry rule (top_trade_rate_algo: ENTER_IMBALANCE, ENTER_LAST_MIN,
# FRESH_LEAN_BELOW; a test keeps them equal): a 5-read mean past ENTER with the latest
# read past LAST_MIN, and only after the mean was seen inside +-CALM_BELOW in the same
# watch (a book leaning since before we looked is no signal); a signal spends the lean.
ENTER = 0.6
LAST_MIN = 0.45
CALM_BELOW = 0.25
# name, label, format
STATS = [
    ("imb_sd", "imbalance spread (sd)", "{:.2f}"),
    ("imb_lean", "standing lean |mean|", "{:.2f}"),
    ("imb_hard", "reads at |imbalance| >= 0.5", "{:.0%}"),
    ("acf1", "persistence after 1 s", "{:.2f}"),
    ("acf5", "persistence after 5 s", "{:.2f}"),
    ("acf30", "persistence after 30 s", "{:.2f}"),
    ("signals_hr", "entry signals per hour (pooled)", "{:.1f}"),
    ("quote_moves", "seconds in which the mid moves", "{:.0%}"),
    ("vol_bps", "mid volatility, bps per second", "{:.1f}"),
    ("spread_bps", "touch spread, bps (feed, not the quote)", "{:.1f}"),
]

Row = tuple[float, float, float, float]  # ts, bid, ask, imbalance


def _corr(pairs: list[tuple[float, float]]) -> float | None:
    if len(pairs) < 30:
        return None
    ma = sum(a for a, _ in pairs) / len(pairs)
    mb = sum(b for _, b in pairs) / len(pairs)
    va = sum((a - ma) ** 2 for a, _ in pairs)
    vb = sum((b - mb) ** 2 for _, b in pairs)
    if va <= 0 or vb <= 0:
        return None
    return sum((a - ma) * (b - mb) for a, b in pairs) / math.sqrt(va * vb)


def series_stats(
    rows: list[Row],
    enter: float = ENTER,
    last_min: float = LAST_MIN,
    calm_below: float = CALM_BELOW,
) -> dict:
    """The statistics of one symbol-day's book reads (time order)."""
    imb = [r[3] for r in rows]
    mids = [(r[1] + r[2]) / 2 for r in rows]
    out = {
        "imb_sd": statistics.pstdev(imb),
        "imb_lean": abs(sum(imb) / len(imb)),
        "imb_hard": sum(abs(x) >= 0.5 for x in imb) / len(imb),
        "spread_bps": statistics.median(
            (r[2] - r[1]) / m * 1e4 for r, m in zip(rows, mids, strict=True)
        ),
    }
    by_second = {round(r[0]): r[3] for r in rows}
    for lag in LAGS:
        out[f"acf{lag}"] = _corr(
            [(x, by_second[t + lag]) for t, x in by_second.items() if t + lag in by_second]
        )
    signals, window, last_ts, calm = 0, [], None, False
    for ts, _, _, x in rows:
        if last_ts is None or ts - last_ts > MAX_GAP:
            window, calm = [], False  # a gap ends the watch, as a new turn would
        last_ts = ts
        window = [*window[-(WINDOW - 1) :], x]
        if len(window) < WINDOW:
            continue
        mean = sum(window) / WINDOW
        if abs(mean) < calm_below:
            calm = True
        if calm and ((mean >= enter and x >= last_min) or (mean <= -enter and x <= -last_min)):
            signals += 1
            calm = False
    out["signals"] = signals
    out["hours"] = len(rows) / 3600
    out["signals_hr"] = signals / out["hours"]
    steps = [
        (mids[i + 1] - mids[i]) / mids[i] * 1e4
        for i in range(len(rows) - 1)
        if 0 < rows[i + 1][0] - rows[i][0] <= 1.6
    ]
    out["quote_moves"] = sum(1 for s in steps if s) / len(steps) if steps else None
    out["vol_bps"] = math.sqrt(sum(s * s for s in steps) / len(steps)) if steps else None
    return out


def compare(
    book_dir: str = BOOK_DIR,
    data_dir: str | None = None,
    start: date = date.min,
    end: date = date.max,
    params: SimParams | None = None,
    min_reads: int = MIN_READS,
) -> dict:
    """Per symbol-day: the recorded book's statistics and the simulator's at
    the same seconds; plus the group medians."""
    store = DataStore(data_dir) if data_dir else None
    sim = MarketSim(store, params or SimParams()) if store else None
    pairs, no_bars, too_few = [], [], 0
    for day, symbol in recorded(book_dir):
        if not start <= day <= end:
            continue
        real = [
            (r.ts, r.bid, r.ask, r.imbalance)
            for r in read(day, symbol, book_dir)
            if r.imbalance is not None
        ]
        if len(real) < min_reads:
            too_few += 1
            continue
        day_start = datetime.combine(day, time.min, NY).timestamp()
        if sim is None or not store.between(symbol, day_start, day_start + 86400):
            no_bars.append((day, symbol))
            continue
        simulated = []
        for ts, *_ in real:
            book = sim.book(symbol, int(ts), WINDOW)
            if book is None:
                continue
            x = book_imbalance(
                [{"price": p, "size": s} for p, s in book[0]],
                [{"price": p, "size": s} for p, s in book[1]],
            )
            if x is not None:
                simulated.append((ts, book[0][0][0], book[1][0][0], x))
        if len(simulated) < min_reads:
            no_bars.append((day, symbol))
            continue
        price = (real[0][1] + real[0][2]) / 2
        pairs.append(
            {
                "day": str(day),
                "symbol": symbol,
                "reads": len(real),
                "tick_bps": tick_size(price) / price * 1e4,
                "real": series_stats(real),
                "sim": series_stats(simulated),
            }
        )
    groups = {}
    for name, keep in (
        ("tick-constrained", lambda p: p["tick_bps"] >= TICK_CONSTRAINED_BPS),
        ("other", lambda p: p["tick_bps"] < TICK_CONSTRAINED_BPS),
    ):
        members = [p for p in pairs if keep(p)]
        groups[name] = {
            "symbol_days": len(members),
            "real": _medians(members, "real"),
            "sim": _medians(members, "sim"),
        }
    return {
        "book_dir": book_dir,
        "pairs": pairs,
        "groups": groups,
        "no_bars": no_bars,
        "too_few": too_few,
        "min_reads": min_reads,
    }


def _medians(members: list[dict], side: str) -> dict:
    """Each statistic's median across symbol-days; the signal rate pooled instead
    (all signals / all hours): most symbol-days have none, so its median is 0."""
    out = {}
    hours = sum(m[side]["hours"] for m in members)
    for key, _, _ in STATS:
        if key == "signals_hr":
            out[key] = sum(m[side]["signals"] for m in members) / hours if hours else None
            continue
        values = [m[side][key] for m in members if m[side][key] is not None]
        out[key] = statistics.median(values) if values else None
    return out


def format_report(result: dict) -> str:
    if not result["pairs"]:
        lines = [f"nothing to compare in {result['book_dir']}", *_too_few_line(result)]
        if result["no_bars"]:
            symbols = ",".join(sorted({s for _, s in result["no_bars"]}))
            lines.append(
                f"{len(result['no_bars'])} recorded symbol-day(s) have no 1-minute bars in the data "
                f"folder; fetch them first: python -m backtest fetch --symbols {symbols} --days 5"
            )
        return "\n".join(lines)
    lines = [
        f"{len(result['pairs'])} symbol-day(s), "
        f"{sum(p['reads'] for p in result['pairs']):,} book reads; medians across symbol-days "
        "(signals: pooled)",
        *_too_few_line(result),
    ]
    for name, group in result["groups"].items():
        if not group["symbol_days"]:
            continue
        lines += [
            "",
            f"{name} ({group['symbol_days']} symbol-day(s))",
            f"  {'':<42}{'real':>8}{'sim':>8}",
        ]
        for key, label, fmt in STATS:
            real, sim = group["real"][key], group["sim"][key]
            lines.append(f"  {label:<42}{_fmt(fmt, real):>8}{_fmt(fmt, sim):>8}")
    if result["no_bars"]:
        symbols = ",".join(sorted({s for _, s in result["no_bars"]}))
        lines += ["", f"skipped (no 1-minute bars for the day): {symbols}"]
    return "\n".join(lines)


def _too_few_line(result: dict) -> list[str]:
    n = result.get("too_few", 0)
    if not n:
        return []
    return [
        f"left out: {n} symbol-day(s) under {result.get('min_reads', MIN_READS)} reads (--min-reads)"
    ]


def _fmt(fmt: str, value: float | None) -> str:
    return "-" if value is None else fmt.format(value)
