"""When companies report next, from the calendar IB's scanner knows (Wall Street Horizon).

IB refuses the calendar itself without a subscription, but its scanner filters stocks by the time of their
next results. ``python -m backtest earnings`` asks it day by day and saves the answer in
``backtest/data/earnings/<day>.parquet``. IB keeps no history of it, so these files are recordings: they say
what was expected on that day, and dates do move."""

import os
from datetime import date, timedelta
from functools import lru_cache

from app.core import paths
from app.core.errors import NotFoundError
from app.core.market_calendar import now_ny
from app.services.company.fundamentals_service import a_day

FOLDER = str(paths.DATA / "earnings")
HOW = "no earnings calendar yet: run `python -m backtest earnings` in backend/ (the backend must be up)"
MAX_AGE = 7  # days: an older calendar isn't an answer any more


@lru_cache(maxsize=8)
def _calendar(path: str, _modified: float) -> dict[str, dict]:
    import pyarrow.parquet as pq  # lazy: most processes that import the services never read this

    return {r["symbol"]: r for r in pq.read_table(path).to_pylist()}


class EarningsService:
    def __init__(self, folder: str = FOLDER) -> None:
        self.folder = folder

    def _known(self, as_of: str | None) -> tuple[str, str, dict[str, dict]]:
        """(day, when it was taken, calendar): the last one saved. For a day asked for, the last one
        from before that day: it is taken after the close."""
        day = a_day(as_of) or now_ny().date().isoformat()
        try:
            names = os.listdir(self.folder)
        except FileNotFoundError:
            names = []
        days = [n[:-8] for n in names if n.endswith(".parquet") and n[:1].isdigit()]
        taken = max((d for d in days if d < day or (as_of is None and d == day)), default=None)
        oldest = (date.fromisoformat(day) - timedelta(MAX_AGE)).isoformat()
        if taken is None or taken < oldest:
            raise NotFoundError(HOW if taken is None else f"the last calendar is of {taken}")
        path = os.path.join(self.folder, f"{taken}.parquet")
        return day, taken, _calendar(path, os.stat(path).st_mtime)

    def next(self, symbol: str, as_of: str | None = None) -> dict:
        """The next results of ``symbol`` from ``as_of`` (default today) on; ``date`` None: none
        expected within the ``horizon`` the calendar covers."""
        day, taken, calendar = self._known(as_of)
        row = calendar.get(symbol.replace(".", " ").replace("-", " "))  # BRK B, as IB writes it
        if row and row["date"] < day:
            row = None  # reported since
        horizon = max((r["date"] for r in calendar.values()), default=taken)
        return {
            "symbol": symbol,
            "as_of": day,
            "date": row["date"] if row else None,
            "when": row["when"] if row else None,
            "days_away": (date.fromisoformat(row["date"]) - date.fromisoformat(day)).days if row else None,
            "taken": taken,
            "horizon": horizon,
        }  # fmt: skip

    def calendar(self, days: int = 7, as_of: str | None = None) -> dict:
        """Who reports in the next ``days`` calendar days, by day."""
        day, taken, calendar = self._known(as_of)
        last = (date.fromisoformat(day) + timedelta(days)).isoformat()
        out: dict[str, dict[str, list[str]]] = {}
        for r in sorted(calendar.values(), key=lambda r: (r["date"], r["symbol"])):
            if day <= r["date"] <= last:
                out.setdefault(r["date"], {}).setdefault(r["when"], []).append(r["symbol"])
        return {"as_of": day, "taken": taken, "days": out}


earnings_service = EarningsService()
