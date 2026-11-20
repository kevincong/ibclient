"""Point-in-time index membership for daily backtests.

A universe chosen today (today's large caps) is survivor-biased: it holds
the later winners and none of the companies that fell out, so any
cross-sectional test on it is skewed toward whatever the winners had in
common. ``Membership`` says which symbols were in the index on each date,
so a strategy picks only from the members of that day.

Format: a CSV with ``date,tickers`` rows, ``tickers`` the comma-joined
members on that date (the fja05680/sp500 "Historical Components" file; see
the README). A date between rows has the members of the latest row before
it. Tickers are as of each date and some get reused by another company
later, so a member counts only on days that symbol has a bar.
Dotted share classes (``BRK.B``) are stored the IB way (``BRK B``).
"""

import bisect
import csv
from datetime import date


def ib_symbol(ticker: str) -> str:
    return ticker.strip().upper().replace(".", " ")


class Membership:
    def __init__(self, snapshots: list[tuple[date, frozenset[str]]]) -> None:
        snapshots = sorted(snapshots)
        self._dates = [d for d, _ in snapshots]
        self._members = [m for _, m in snapshots]

    @classmethod
    def load(cls, path: str) -> Membership:
        with open(path, newline="") as f:
            rows = [
                (
                    date.fromisoformat(r["date"]),
                    frozenset(ib_symbol(t) for t in r["tickers"].split(",") if t.strip()),
                )
                for r in csv.DictReader(f)
            ]
        if not rows:
            raise ValueError(f"{path}: no membership rows")
        return cls(rows)

    @property
    def first(self) -> date:
        return self._dates[0]

    @property
    def last(self) -> date:
        return self._dates[-1]

    def on(self, day: date) -> frozenset[str]:
        """Members on ``day`` (empty before the first snapshot)."""
        i = bisect.bisect_right(self._dates, day) - 1
        return self._members[i] if i >= 0 else frozenset()

    def ever(self, start: date | None = None, end: date | None = None) -> set[str]:
        """Every symbol that was a member at some point in ``start..end``."""
        out: set[str] = set()
        lo = max(0, bisect.bisect_right(self._dates, start) - 1) if start else 0
        for d, members in zip(self._dates[lo:], self._members[lo:], strict=True):
            if end and d > end:
                break
            out |= members
        return out
