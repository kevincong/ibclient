"""Later splits, read off IB's own bars: ``python -m backtest splits``.

IB adjusts past bars for every later split: before a 1-for-10 reverse split it multiplies the prices by 10 and
divides the volumes by 10. Real volumes are whole shares, so what makes a stretch of volumes whole again is the
factor: one decimal before a 1-for-10, multiples of ten before a 10-for-1. No outside data needed.

It matters for more than sizes and fees (see bars.py). A filter such as "price >= $5" on adjusted prices looks
into the future: LCID reads $33 in March 2024 and passes, but it traded at $3.30. It reads $33 only because it
fell far enough to need a reverse split in 2025, so the filter fills a universe with later losers.

Unknown stays unknown: a spin-off or an odd ratio (1-for-12.5) leaves no whole number, and IB's six decimals
say nothing about factors over 40,000. A split's day can be off by a day or two when the volumes around it
happen to fit both sides.
"""

import json
import math
import os
from collections.abc import Sequence
from datetime import date, timedelta
from itertools import groupby
from typing import NamedTuple

from backtest.bars import DataStore, ny_date

STRETCH = 12  # days read together to find which factors occur at all
MIN_DAYS = 8
MOST = 40_000

_REVERSE = (
    2,
    3,
    4,
    5,
    6,
    7,
    8,
    9,
    10,
    12,
    14,
    15,
    16,
    18,
    20,
    22,
    23,
    24,
    25,
    28,
    30,
    32,
    35,
    38,
    40,
    42,
    45,
    50,
)
_REVERSE += (
    55,
    60,
    65,
    70,
    75,
    80,
    85,
    90,
    100,
    110,
    120,
    125,
    130,
    135,
    140,
    150,
    160,
    180,
    190,
    200,
    220,
    225,
)
_REVERSE += (
    250,
    300,
    325,
    350,
    400,
    450,
    500,
    600,
    750,
    800,
    1000,
    1500,
    2000,
    2500,
    3000,
    4000,
    5000,
)
_FORWARD = (
    2,
    3,
    4,
    5,
    6,
    7,
    8,
    9,
    10,
    12,
    15,
    20,
    25,
    30,
    40,
    50,
)  # never 100: round lots aren't a split


def _products() -> list[int]:
    """Every factor up to three reverse splits in a row can leave, smallest first."""
    out = {a * b for a in (1, *_REVERSE) for b in (1, *_REVERSE)}
    out |= {n * c for n in tuple(out) for c in _REVERSE if n * c <= MOST}
    return sorted(n for n in out if 1 < n <= MOST)


_UP = _products()


def _fits(volume: float, f: float) -> bool:
    shares = volume * f
    slack = max(0.011, 1.2e-6 * f) if f >= 1 else 1e-6  # IB keeps six decimals
    return shares > 0.9 and abs(shares - round(shares)) <= slack


def factor(volumes: Sequence[float]) -> float | None:
    """The smallest factor that makes a stretch of volumes whole (10: a later 1-for-10; 0.1: a later 10-for-1; 1: none),
    one odd day allowed. None when too few days traded or nothing fits."""
    traded = [v for v in volumes if v > 0]
    if len(traded) < MIN_DAYS:
        return None

    def fit(f: float) -> bool:
        odd = 0
        for v in traded:
            odd += not _fits(v, f)
            if odd > 1:
                return False
        return True

    if not fit(1):
        return next((float(n) for n in _UP if fit(n)), None)
    if fit(1 / 100):  # round lots, not a split
        return 1.0
    return next((1 / n for n in reversed(_FORWARD) if fit(1 / n)), 1.0)


# What a day costs under each reading, as -log of how likely its volume is: a grid ``f`` times as fine is ``f`` times
# less likely to hold just this volume, and any number at all sits on IB's grid of a millionth.
UNKNOWN, ODD, CHANGE, ENDS_ADJUSTED = math.log(1e6), 17.0, 15.0, 10.0


def factors(volumes: Sequence[float]) -> list[float | None]:
    """The factor of every day of a volume series, oldest first: the likeliest history with few changes."""
    seen = {factor(volumes[i : i + STRETCH]) for i in range(0, len(volumes), STRETCH)} | {1.0}
    if seen <= {1.0, None} and all(v <= 0 or _fits(v, 1) for v in volumes):
        return [1.0] * len(volumes)
    states = [*sorted(f for f in seen if f), None]
    cost, came = [0.0] * len(states), []
    for v in volumes:
        best = min(range(len(states)), key=cost.__getitem__)
        moved = cost[best] + CHANGE
        came.append([k if cost[k] <= moved else best for k in range(len(states))])
        cost = [min(c, moved) + _cost(v, f) for c, f in zip(cost, states, strict=True)]
    # Most data ends after its last split; one that ends before it is fractional to the last day.
    k = min(range(len(states)), key=lambda k: cost[k] + (0 if states[k] == 1 else ENDS_ADJUSTED))
    out = []
    for back in reversed(came):
        out.append(states[k])
        k = back[k]
    return out[::-1]


def _cost(volume: float, f: float | None) -> float:
    if volume <= 0:
        return 0.0
    if f is None:
        return UNKNOWN
    return math.log(f) if _fits(volume, f) else ODD


class Found(NamedTuple):
    last: str  # the day whose scale all of the symbol's bars share: its last 1-minute bar's (else its last daily one's)
    close: float  # that day's close as the file has it
    splits: list[
        tuple[str, float]
    ]  # (first day on the new scale, new shares per old share), as splits.json has them
    unclear: list[tuple[str, str]]  # spans without a factor

    @property
    def later(self) -> float:
        """New shares per old share of everything after ``last``: what turns the file's prices into real ones."""
        return math.prod(ratio for day, ratio in self.splits if day > self.last)


def find(store: DataStore, symbol: str) -> Found | None:
    """The splits in a symbol's bars as IB sent them (the daily ones, else the 1-minute ones added up by day). A split
    after the last bar is dated the day after it: its real day isn't in the data."""
    minutes, daily = store.raw(symbol, "1min"), store.raw(symbol, "1day")
    days: dict[str, tuple[float, float]] = {}
    for bar in daily or minutes:
        day = str(ny_date(bar.ts))
        days[day] = (round(days.get(day, (0.0, 0.0))[0] + bar.volume, 6), bar.close)
    if not days:
        return None
    names, got = list(days), factors([v for v, _ in days.values()])
    splits, unclear, i, before = [], [], 0, None
    for f, run in groupby(got):
        k = len(list(run))
        if f is None:
            unclear.append((names[i], names[i + k - 1]))
        else:
            if before is not None and f != before:
                splits.append((names[i], round(f / before, 8)))
            before = f
        i += k
    if got[-1] not in (1, None):
        splits.append(
            (str(date.fromisoformat(names[-1]) + timedelta(days=1)), round(1 / got[-1], 8))
        )
    last = min(str(ny_date((minutes or daily)[-1].ts)), names[-1])
    return Found(last, days[max(d for d in names if d <= last)][1], splits, unclear)


def words(ratio: float) -> str:
    """0.05 -> 1-for-20, 10 -> 10-for-1."""
    return f"{ratio:g}-for-1" if ratio >= 1 else f"1-for-{1 / ratio:g}"


def report(store: DataStore, symbols: list[str], write: bool = False) -> list[str]:
    """What a data folder's bars say about splits, a line each, next to its splits.json; with ``write`` that file gets the
    symbols it lacks (rows it has are never changed)."""
    lines, added, adjusted, unclear = [], {}, 0, 0
    for symbol in symbols:
        x = find(store, symbol)
        if x is None:
            continue
        name = f"{symbol:<6}"
        adjusted, unclear = adjusted + bool(x.splits), unclear + bool(x.unclear)
        lines += [f"{name} {words(ratio)} on {day}" for day, ratio in x.splits if day <= x.last]
        lines += [
            f"{name} {a}..{b}: no whole factor (a spin-off, an odd ratio, too few trades)"
            for a, b in x.unclear
        ]
        known = math.prod(ratio for day, ratio in store.splits(symbol) if day > x.last)
        if x.later == known == 1:
            continue
        what = f"{name} {words(x.later)} after {x.last}: its close there was {x.close * x.later:.2f}, the file says {x.close:g}"
        if math.isclose(known, x.later, rel_tol=1e-6):
            lines.append(f"{what}; splits.json has it")
        elif store.splits(symbol):
            lines.append(f"{what}; BUT splits.json says {words(known)}: check its rows")
        else:
            lines.append(f"{what}; not in splits.json")
            added[symbol] = [[day, ratio] for day, ratio in x.splits if day > x.last]
    lines.append(
        f"{len(symbols)} symbols, {adjusted} adjusted for a split, {unclear} partly unclear"
    )
    if write and added:
        path = os.path.join(store.root, "splits.json")
        rows = {}
        if os.path.exists(path):
            with open(path) as f:
                rows = json.load(f)
        with open(path, "w") as f:
            json.dump(rows | added, f, indent=1)
        lines.append(f"added to {path}: {', '.join(added)}")
    return lines
