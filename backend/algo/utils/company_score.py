"""A company's score from its reported figures, 0..1: top trade rate's pullback rule trades only the
better half.

Each of four figures is ranked against every company in the SEC file (``python -m backtest
fundamentals``; only what was filed before the day counts): sales growth (latest quarter against the
same a year ago), net income over assets and operating cash flow over assets (four quarters), and
diluted shares against a year ago (fewer is better). The score is the plain average of the ranks.
No score with fewer than three figures, or with less cash than the company burned in the last year.
"""

import json
import os
from bisect import bisect_left, bisect_right
from functools import lru_cache
from itertools import groupby
from statistics import median

from app.core.company import fundamentals

FOLDER = os.path.join(os.path.dirname(__file__), "..", "..", "backtest", "data", "fundamentals")
COLUMNS = ("item", "tag", "unit", "start", "end", "value", "filed", "form")
LOWER_IS_BETTER = {"dilution"}
MIN_FIGURES = 3
# A share count that doubled or halved in a year is most often a split the filing didn't restate
SPLIT_LIKE = (-0.5, 1.0)


def figures(known: dict) -> dict[str, float]:
    """The figures of ``fundamentals.known_on`` that can be ranked."""
    assets = known["balance"].get("assets")
    year = known["four_quarters"]
    out = {"growth": known["growth"].get("revenue")}
    if assets and assets > 0:
        for name, item in (("profit", "net_income"), ("cash", "operating_cash")):
            value = year.get(item)
            out[name] = None if value is None else value / assets
    shares = known["growth"].get("shares_diluted")
    if shares is not None and SPLIT_LIKE[0] < shares < SPLIT_LIKE[1]:
        out["dilution"] = shares
    return {k: v for k, v in out.items() if v is not None}


def burns_too_much(known: dict) -> bool:
    """Less cash on hand than the business burned over the last four quarters."""
    cash = known["balance"].get("cash")
    flow = known["four_quarters"].get("operating_cash")
    return cash is not None and flow is not None and flow < 0 and cash < -flow


class Scores:
    """The day's scores: ``of(symbol)`` for one company, ``middle`` = the half-way score."""

    def __init__(self, day: str, folder: str = FOLDER) -> None:
        import pyarrow.parquet as pq  # lazy: only the pullback rule reads this

        with open(os.path.join(folder, "index.json")) as f:
            symbols = json.load(f)["symbols"]
        table = pq.read_table(os.path.join(folder, "facts.parquet"), columns=["cik", *COLUMNS])
        rows = zip(*(table[c].to_pylist() for c in ("cik", *COLUMNS)), strict=True)
        known = {}
        for cik, group in groupby(sorted(rows, key=lambda r: r[0]), key=lambda r: r[0]):
            got = fundamentals.known_on([r[1:] for r in group], day)
            if got:
                known[cik] = got
        self._cik = {symbol: c["cik"] for symbol, c in symbols.items()}
        self._figures = {cik: figures(k) for cik, k in known.items()}
        self._burning = {cik for cik, k in known.items() if burns_too_much(k)}
        self._all: dict[str, list[float]] = {}
        for got in self._figures.values():
            for name, value in got.items():
                self._all.setdefault(name, []).append(value)
        for values in self._all.values():
            values.sort()
        scores = [s for cik in self._figures if (s := self._score(cik)) is not None]
        self.middle = median(scores) if scores else 1.0

    def _score(self, cik: int) -> float | None:
        got = self._figures.get(cik, {})
        if cik in self._burning or len(got) < MIN_FIGURES:
            return None
        ranks = []
        for name, value in got.items():
            values = self._all[name]
            rank = (bisect_left(values, value) + bisect_right(values, value)) / 2 / len(values)
            ranks.append(1 - rank if name in LOWER_IS_BETTER else rank)
        return sum(ranks) / len(ranks)

    def of(self, symbol: str) -> float | None:
        cik = self._cik.get(symbol.replace(".", "-").replace(" ", "-"))
        return None if cik is None else self._score(cik)


@lru_cache(maxsize=2)
def for_day(day: str, folder: str | None = None) -> Scores:
    return Scores(day, folder or FOLDER)
