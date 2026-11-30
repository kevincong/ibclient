"""Measure the book's edge from recorded Level 2 data.

The simulator skews its modelled book by ``sim.edge`` x the price move over
the next ``sim.edge_horizon`` seconds, expressed in units of the symbol's
per-second volatility and clipped at 3. This module measures the same thing
on books recorded live (``algo/utils/book_recorder.py``): the correlation between
the imbalance the top trade rate algo computes and that normalized move.

Three read-outs:

* the correlation at several horizons, for a single read and for the
  5-read mean the algo enters on, with an interval from resampling
  symbol-days (per-second reads are far from independent);
* what followed the algo's entry signal: how often the price went its way,
  by how much, against the half-spread an entry pays;
* the same measurement on the simulator's own book at known ``sim.edge``
  values, which turns the measured correlation into the ``sim.edge`` to
  backtest with.
"""

import itertools
import math
import random
import statistics
from bisect import bisect_right
from datetime import date, datetime, time

from app.core.market_calendar import NY
from utils.indicators import book_imbalance

from .book import BOOK_DIR, BookRow, read, recorded
from .data import DataStore
from .synth import MarketSim, SimParams, rth_bounds, tick_size

HORIZONS = (5, 15, 30, 60, 120)
WINDOW = 5  # reads in the algo's entry window (IMBALANCE_WINDOW)
MAX_GAP = 3.0  # seconds: reads further apart are not consecutive
FORWARD_TOLERANCE = 6.0  # the price "h seconds later" may be this stale
SIGNAL_REFRACTORY = 60.0  # one signal per symbol per this many seconds
CLIP = 3.0
SIM_EDGES = (0.0, 0.1, 0.2, 0.3)
# Symbol-days simulated to calibrate against. With 6 the simulator's own
# correlation at sim.edge 0 came out anywhere in about ±0.03 (as large as
# the real one), which moved the reported sim.edge by 0.03-0.05; 30 keeps it
# near 0 at about a minute's run.
SIM_SAMPLES = 30
BOOTSTRAPS = 400
MIN_SYMBOL_DAYS = 20  # below this the report says the sample is too small
MIN_READS = 50_000


class Corr:
    """Sufficient statistics of a correlation; add them up across clusters."""

    __slots__ = ("n", "sx", "sxx", "sxy", "sy", "syy")

    def __init__(self) -> None:
        self.n = 0
        self.sx = self.sy = self.sxx = self.syy = self.sxy = 0.0

    def add(self, x: float, y: float) -> None:
        self.n += 1
        self.sx += x
        self.sy += y
        self.sxx += x * x
        self.syy += y * y
        self.sxy += x * y

    def merge(self, other: Corr) -> None:
        self.n += other.n
        self.sx += other.sx
        self.sy += other.sy
        self.sxx += other.sxx
        self.syy += other.syy
        self.sxy += other.sxy

    def value(self) -> float | None:
        if self.n < 3:
            return None
        vx = self.sxx - self.sx * self.sx / self.n
        vy = self.syy - self.sy * self.sy / self.n
        if vx <= 0 or vy <= 0:
            return None
        return (self.sxy - self.sx * self.sy / self.n) / math.sqrt(vx * vy)


def _pooled(parts: list[Corr]) -> Corr:
    total = Corr()
    for part in parts:
        total.merge(part)
    return total


def _interval(parts: list[Corr], rng: random.Random) -> tuple[float, float] | None:
    """90% interval of the pooled correlation, resampling clusters."""
    parts = [p for p in parts if p.n]
    if len(parts) < 5:
        return None
    values = []
    for _ in range(BOOTSTRAPS):
        value = _pooled(rng.choices(parts, k=len(parts))).value()
        if value is not None:
            values.append(value)
    if len(values) < BOOTSTRAPS // 2:
        return None
    values.sort()
    return values[int(0.05 * len(values))], values[int(0.95 * len(values)) - 1]


def _sigma(rows: list[BookRow]) -> float:
    """Per-second volatility of the mid, from consecutive reads."""
    squares = seconds = 0.0
    for a, b in itertools.pairwise(rows):
        dt = b.ts - a.ts
        if 0 < dt <= MAX_GAP:
            squares += (b.mid - a.mid) ** 2
            seconds += dt
    sigma = math.sqrt(squares / seconds) if seconds else 0.0
    return max(sigma, tick_size(rows[0].mid) / 4)


def measure_series(
    rows: list[BookRow], horizons: tuple[int, ...], enter: float, last_min: float
) -> dict:
    """One symbol-day: correlation statistics and signal outcomes per horizon."""
    out = {
        "reads": sum(1 for r in rows if r.imbalance is not None),
        "single": {h: Corr() for h in horizons},
        "mean": {h: Corr() for h in horizons},
        "signals": {h: [] for h in horizons},  # (move in the signal's favour bps, half-spread bps)
    }
    if len(rows) < 2:
        return out
    sigma = _sigma(rows)
    times = [r.ts for r in rows]
    window: list[float] = []
    last_ts = None
    last_signal = float("-inf")
    for i, row in enumerate(rows):
        if row.imbalance is None:
            continue
        if last_ts is None or row.ts - last_ts > MAX_GAP:
            window = []  # the window must be consecutive reads
        last_ts = row.ts
        window = [*window[-(WINDOW - 1) :], row.imbalance]
        mean = sum(window) / WINDOW if len(window) == WINDOW else None
        side = 0
        if mean is not None and row.ts - last_signal >= SIGNAL_REFRACTORY:
            if mean >= enter and row.imbalance >= last_min:
                side = 1
            elif mean <= -enter and row.imbalance <= -last_min:
                side = -1
            if side:
                last_signal = row.ts
        for h in horizons:
            j = bisect_right(times, row.ts + h) - 1
            if j <= i or times[j] < row.ts + h - FORWARD_TOLERANCE:
                continue  # nothing recorded that long after this read
            move = rows[j].mid - row.mid
            z = max(-CLIP, min(CLIP, move / (sigma * math.sqrt(h))))
            out["single"][h].add(row.imbalance, z)
            if mean is not None:
                out["mean"][h].add(mean, z)
            if side:
                out["signals"][h].append(
                    (side * move / row.mid * 1e4, (row.ask - row.bid) / 2 / row.mid * 1e4)
                )
    return out


def _summary(parts: list[dict], horizons: tuple[int, ...], rng: random.Random) -> dict:
    rows = []
    for h in horizons:
        single = [p["single"][h] for p in parts]
        mean = [p["mean"][h] for p in parts]
        moves = [m for p in parts for m, _ in p["signals"][h]]
        spreads = [s for p in parts for _, s in p["signals"][h]]
        n = len(moves)
        avg = sum(moves) / n if n else None
        sd = math.sqrt(sum((m - avg) ** 2 for m in moves) / (n - 1)) if n > 1 else None
        rows.append(
            {
                "horizon": h,
                "reads": _pooled(single).n,
                "corr": _pooled(single).value(),
                "corr_interval": _interval(single, rng),
                "corr_mean": _pooled(mean).value(),
                "corr_mean_interval": _interval(mean, rng),
                "signals": n,
                # Of the signals after which the mid moved at all.
                "hit_rate": _share_positive(moves),
                "move_bps": avg,
                "move_t": avg / (sd / math.sqrt(n)) if sd else None,
                "half_spread_bps": sum(spreads) / n if n else None,
                "robust": _robust(parts, h),
            }
        )
    return {
        "symbol_days": sum(1 for p in parts if p["reads"]),
        "reads": sum(p["reads"] for p in parts),
        "horizons": rows,
    }


TRIM = 0.1  # the trimmed mean drops this share of the signal moves at each end
TOP_DAYS = 3  # the mean is also shown without the symbol-days that drive it most


def _robust(parts: list[dict], h: int) -> dict:
    """Whether a few moves or a few symbol-days carry the average move after a signal: the
    median, a trimmed mean, and the mean without the TOP_DAYS symbol-days that push it most in
    its own direction (largest summed moves of the total's sign), with their labels and their
    share of the total."""
    by_day = [(p.get("label", "?"), [m for m, _ in p["signals"][h]]) for p in parts]
    moves = sorted(m for _, ms in by_day for m in ms)
    n = len(moves)
    if not n:
        return {}
    k = int(n * TRIM)
    kept = moves[k : n - k] or moves
    total = sum(moves)
    sign = 1 if total >= 0 else -1
    ranked = sorted((d for d in by_day if d[1]), key=lambda d: sign * sum(d[1]), reverse=True)
    top, rest = ranked[:TOP_DAYS], [m for _, ms in ranked[TOP_DAYS:] for m in ms]
    return {
        "median_bps": statistics.median(moves),
        "trimmed_bps": sum(kept) / len(kept),
        "ex_top_bps": sum(rest) / len(rest) if rest else None,
        "ex_top_signals": len(rest),
        "top_days": [(label, sum(ms)) for label, ms in top],
        "top_share": sum(sum(ms) for _, ms in top) / total if total else None,
    }


def _share_positive(moves: list[float]) -> float | None:
    moved = [m for m in moves if m]
    return sum(1 for m in moved if m > 0) / len(moved) if moved else None


def simulated_rows(sim: MarketSim, symbol: str, day: date) -> list[BookRow]:
    """The simulator's book for a symbol's regular session, read every second
    the way the recorder reads the live one."""
    bounds = rth_bounds(day)
    if bounds is None:
        return []
    rows = []
    for t in range(int(bounds[0]), int(bounds[1])):
        book = sim.book(symbol, t, WINDOW)
        if book is None:
            continue
        bids = [{"price": p, "size": s} for p, s in book[0]]
        asks = [{"price": p, "size": s} for p, s in book[1]]
        imbalance = book_imbalance(bids, asks)
        if imbalance is not None:
            rows.append(BookRow(float(t), book[0][0][0], book[1][0][0], imbalance, [], []))
    return rows


def calibrate(
    store: DataStore, pairs: list[tuple[date, str]], horizon: int, enter: float, last_min: float
) -> list[dict]:
    """The measurement applied to the simulator's book at known edges."""
    out = []
    for edge in SIM_EDGES:
        sim = MarketSim(store, SimParams(edge=edge, edge_horizon=horizon))
        parts = [
            measure_series(simulated_rows(sim, symbol, day), (horizon,), enter, last_min)
            for day, symbol in pairs
        ]
        out.append(
            {
                "edge": edge,
                "corr": _pooled([p["single"][horizon] for p in parts]).value(),
                "corr_mean": _pooled([p["mean"][horizon] for p in parts]).value(),
            }
        )
    return out


def sim_edge_for(corr: float | None, table: list[dict], key: str = "corr") -> float | None:
    """The ``sim.edge`` whose book shows this correlation (linear between the
    calibrated points, extended past the last one; never below 0)."""
    points = [(row[key], row["edge"]) for row in table if row[key] is not None]
    if corr is None or len(points) < 2:
        return None
    points.sort()
    for (c0, e0), (c1, e1) in itertools.pairwise(points):
        if corr <= c1 or (c1, e1) == points[-1]:
            if c1 == c0:
                return e0
            return max(0.0, e0 + (corr - c0) * (e1 - e0) / (c1 - c0))
    return None


def _calibration_pairs(store: DataStore, pairs: list[tuple[date, str]]) -> list[tuple[date, str]]:
    """Symbol-days with bars to simulate: recorded ones first, else the latest in the store."""

    def has_bars(day: date, symbol: str) -> bool:
        start = datetime.combine(day, time.min, NY).timestamp()
        return bool(store.between(symbol, start, start + 86400))

    chosen = [p for p in pairs if has_bars(*p)][-SIM_SAMPLES:]
    if len(chosen) < SIM_SAMPLES:
        days = store.days()[-2:]
        for symbol in store.symbols():
            for day in days:
                if (
                    len(chosen) < SIM_SAMPLES
                    and (day, symbol) not in chosen
                    and has_bars(day, symbol)
                ):
                    chosen.append((day, symbol))
    return chosen


def measure(
    book_dir: str = BOOK_DIR,
    data_dir: str | None = None,
    start: date = date.min,
    end: date = date.max,
    horizons: tuple[int, ...] = HORIZONS,
    sim_horizon: int = 60,
    enter: float = 0.6,
    last_min: float = 0.45,
) -> dict:
    """Everything the report shows, as a dict."""
    pairs = [(d, s) for d, s in recorded(book_dir) if start <= d <= end]
    rng = random.Random(1)
    horizons = tuple(sorted({*horizons, sim_horizon}))
    parts = [
        measure_series(read(day, symbol, book_dir), horizons, enter, last_min)
        | {"label": f"{day} {symbol}"}
        for day, symbol in pairs
    ]
    result = _summary(parts, horizons, rng)
    result |= {
        "book_dir": book_dir,
        "days": len({d for d, _ in pairs}),
        "enter": enter,
        "last_min": last_min,
        "sim_horizon": sim_horizon,
        "calibration": [],
        "sim_edge": None,
        "sim_edge_interval": None,
    }
    if data_dir:
        store = DataStore(data_dir)
        sample = _calibration_pairs(store, pairs)
        if sample:
            table = calibrate(store, sample, sim_horizon, enter, last_min)
            row = next(r for r in result["horizons"] if r["horizon"] == sim_horizon)
            result["calibration"] = table
            result["calibration_symbol_days"] = len(sample)
            result["sim_edge"] = sim_edge_for(row["corr"], table)
            if row["corr_interval"]:
                result["sim_edge_interval"] = tuple(
                    sim_edge_for(c, table) for c in row["corr_interval"]
                )
    return result


def _corr_text(value: float | None, interval: tuple[float, float] | None) -> str:
    if value is None:
        return "-"
    text = f"{value:+.3f}"
    return f"{text} [{interval[0]:+.3f}, {interval[1]:+.3f}]" if interval else text


def format_report(result: dict) -> str:
    if not result["reads"]:
        return (
            f"no book recordings in {result['book_dir']} for that range — run "
            "algo/utils/book_recorder.py during the regular session first"
        )
    lines = [
        f"Book recordings: {result['days']} day(s), {result['symbol_days']} symbol-day(s), "
        f"{result['reads']:,} book reads ({result['book_dir']})",
        "",
        "Imbalance vs the move that follows: correlation [90% interval over symbol-days]",
        f"{'horizon':>8}{'reads':>10}  {'single read':<26}{'5-read mean':<26}",
    ]
    for row in result["horizons"]:
        lines.append(
            f"{row['horizon']:>6} s{row['reads']:>10,}  "
            f"{_corr_text(row['corr'], row['corr_interval']):<26}"
            f"{_corr_text(row['corr_mean'], row['corr_mean_interval']):<26}"
        )
    lines += [
        "",
        f"After the entry signal (5-read mean >= {result['enter']:g}, last >= "
        f"{result['last_min']:g}; one per symbol per minute)",
        f"{'horizon':>8}{'signals':>9}{'right way':>11}{'avg move its way':>19}{'t':>7}"
        f"{'half-spread':>13}",
    ]
    for row in result["horizons"]:
        if not row["signals"]:
            lines.append(f"{row['horizon']:>6} s{0:>9}")
            continue
        t = f"{row['move_t']:+.1f}" if row["move_t"] is not None else "-"
        hit = f"{row['hit_rate']:.0%}" if row["hit_rate"] is not None else "-"
        lines.append(
            f"{row['horizon']:>6} s{row['signals']:>9}{hit:>10} "
            f"{row['move_bps']:>+15.1f} bps{t:>7}{row['half_spread_bps']:>9.1f} bps"
        )
    robust = [r for r in result["horizons"] if r.get("robust")]
    if robust:
        lines += [
            "",
            f"Is the average move carried by a few? (median, {TRIM:.0%}-trimmed mean, mean without "
            f"the {TOP_DAYS} symbol-days that push the mean most its way, and their share of the total)",
            f"{'horizon':>8}{'mean':>8}{'median':>9}{'trimmed':>9}{'ex-top':>9}{'top share':>11}"
            "  top symbol-days",
        ]
        for row in robust:
            r = row["robust"]
            share = f"{r['top_share']:.0%}" if r["top_share"] is not None else "-"
            top = ", ".join(f"{label} {s:+.0f}" for label, s in r["top_days"])
            lines.append(
                f"{row['horizon']:>6} s{row['move_bps']:>+8.1f}{r['median_bps']:>+9.1f}"
                f"{r['trimmed_bps']:>+9.1f}"
                f"{_bps(r['ex_top_bps']):>9}{share:>11}  {top}"
            )
    if result["calibration"]:
        h = result["sim_horizon"]
        lines += [
            "",
            f"The same measurement on the simulator's book ({h} s, "
            f"{result['calibration_symbol_days']} symbol-day(s))",
            f"{'sim.edge':>9}  {'single read':>12}  {'5-read mean':>12}",
        ]
        for row in result["calibration"]:
            lines.append(
                f"{row['edge']:>9g}  {_num(row['corr']):>12}  {_num(row['corr_mean']):>12}"
            )
        if result["sim_edge"] is not None:
            text = f"Measured single-read correlation at {h} s ~ sim.edge {result['sim_edge']:.2f}"
            if result["sim_edge_interval"] and None not in result["sim_edge_interval"]:
                low, high = result["sim_edge_interval"]
                text += f" (90% interval {low:.2f} to {high:.2f})"
            lines += ["", text]
    if result["symbol_days"] < MIN_SYMBOL_DAYS or result["reads"] < MIN_READS:
        lines += [
            "",
            f"Too little data to conclude: aim for {MIN_SYMBOL_DAYS}+ symbol-days and "
            f"{MIN_READS:,}+ reads (a few full sessions).",
        ]
    return "\n".join(lines)


def _bps(value: float | None) -> str:
    return "-" if value is None else f"{value:+.1f}"


def _num(value: float | None) -> str:
    return "-" if value is None else f"{value:+.3f}"
