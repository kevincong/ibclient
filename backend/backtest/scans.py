"""Recorded IB scanner results: ``backtest/data/scans/<NY date>/<SCAN_CODE>.csv``.

IB keeps no scanner history, and a scan row is only a ranked symbol (no gap
%, no relative volume), so the only way to backtest a universe picked by a
scanner (market-wide stocks in play for ORB, the day's gap lists for gap
continuation, closing imbalances) is to record the scans as they happen.
``algo/utils/scan_recorder.py`` runs :data:`JOBS` on every trading day and
appends one row per symbol per snapshot: ``ts``, ``ny``, ``slot`` (the
scheduled New York time the snapshot belongs to), ``rank`` (0 = first) and
``symbol``. A scan that answered with no rows still writes one row with rank
-1 and no symbol, so "nothing matched" can be told from "not recorded".
1-minute bars for the recorded names can be fetched afterwards (IB serves
months of them; ``fetch --scans DAY,...``), which is what makes each recorded
day backtestable: :class:`SimScans` then serves the recordings as the
simulated backend's ``/watchlist/scan/{code}``.
"""

import csv
import os
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from app.core.market_calendar import NY, close_shifted, is_trading_day

from . import DATA_DIR, columnar

SCAN_DIR = os.path.join(DATA_DIR, "scans")
FIELDS = ["ts", "ny", "slot", "rank", "symbol"]

# Tradable names only: without these the lists are mostly sub-$5 stocks.
CORE = {"price_above": "5", "avg_volume_above": "1000000", "market_cap_above_m": "1000"}


@dataclass(frozen=True)
class Job:
    """Snapshot ``code`` every ``every`` minutes from ``start`` while < ``end``
    (New York time). ``close_anchored`` windows move with an early close. ``save_as``: the
    recording's own name when a code is recorded twice for different uses (default the code)."""

    code: str
    start: str
    end: str
    every: int
    params: dict = field(default_factory=dict)
    close_anchored: bool = False
    limit: int = 50
    save_as: str = ""

    @property
    def name(self) -> str:
        """The file the snapshots go to (``<name>.csv``)."""
        return self.save_as or self.code

    def slots(self, day: date) -> list[datetime]:
        def at(hhmm: str) -> datetime:
            t = time.fromisoformat(hhmm)
            moment = datetime.combine(day, t)
            if self.close_anchored:
                moment = datetime.combine(day, close_shifted(t, moment))
            return moment

        out, t, end = [], at(self.start), at(self.end)
        while t < end:
            out.append(t)
            t += timedelta(minutes=self.every)
        return out


CORP = {**CORE, "filter": "stkTypes=inc:CORP"}  # common stock only: no ETFs

JOBS = [
    # The pre-market, for a test of top trade rate there: the algo's own list as it asks for it (IB
    # may serve it empty outside the regular session: rank -1 rows then say so), and two lists that
    # do answer. Files of their own (``<CODE>_PRE``): replays and studies of the regular session
    # read the others by code.
    Job(
        "TOP_TRADE_RATE",
        "07:00",
        "09:30",
        1,
        {"location": "STK.US"},
        save_as="TOP_TRADE_RATE_PRE",
    ),
    Job("HOT_BY_VOLUME", "07:00", "09:30", 1, CORE, save_as="HOT_BY_VOLUME_PRE"),
    Job("TOP_PERC_GAIN", "07:00", "09:30", 5, CORE, save_as="TOP_PERC_GAIN_PRE"),
    # Opening auction imbalance, every minute of the half hour before the open (IB's lists are full
    # then and gone minutes after it: probed 2026-12-22). In files of their own, so what reads the
    # closing lists below, by code, never meets a morning one.
    Job(
        "TOP_STOCK_BUY_IMBALANCE_ADV_RATIO",
        "09:00",
        "09:30",
        1,
        CORP,
        save_as="TOP_STOCK_BUY_IMBALANCE_ADV_RATIO_OPEN",
    ),
    Job(
        "TOP_STOCK_SELL_IMBALANCE_ADV_RATIO",
        "09:00",
        "09:30",
        1,
        CORP,
        save_as="TOP_STOCK_SELL_IMBALANCE_ADV_RATIO_OPEN",
    ),
    # The day's gap lists, while gap continuation picks its names (10:00).
    Job("HIGH_OPEN_GAP", "09:31", "10:31", 15, CORE),
    Job("LOW_OPEN_GAP", "09:31", "10:31", 15, CORE),
    # Stocks in play: short-term volume against the name's own average, and
    # IB's "hot by volume", through ORB's opening range and entry window.
    Job("SCAN_stVolumeVsAvg5min_DESC", "09:30", "11:30", 5, CORP),
    Job("HOT_BY_VOLUME", "09:30", "11:30", 5, CORE),
    # Closing auction imbalance, the last 15 minutes before the close.
    Job("TOP_STOCK_BUY_IMBALANCE_ADV_RATIO", "15:45", "16:00", 1, CORE, close_anchored=True),
    Job("TOP_STOCK_SELL_IMBALANCE_ADV_RATIO", "15:45", "16:00", 1, CORE, close_anchored=True),
    # Top trade rate's own universe, asked as the algo asks it (``/watchlist/top-trade-rate``:
    # no filters) every minute, but 50 rows: the algo reads the top 20, and the first 20 of a
    # 50-row answer are the 20-row answer (checked live 2026-12-02), so replays of the algo are
    # unchanged (the simulator cuts to the asked limit) while a wider universe can be tested.
    Job("TOP_TRADE_RATE", "09:30", "16:00", 1, {"location": "STK.US"}, limit=50),
    # Halts, to count how often the algos' names are hit.
    Job("HALTED", "09:30", "16:00", 5, CORE, close_anchored=False),
    # The day's biggest movers going into the close (15:45, 15:50, 15:55; moved by an early
    # close): next-day reversal / continuation of losers and gainers (IB's list covers all US
    # stocks; one rebuilt from daily bars only what a dataset holds).
    Job("TOP_PERC_LOSE", "15:45", "16:00", 5, CORE, close_anchored=True),
    Job("TOP_PERC_GAIN", "15:45", "16:00", 5, CORE, close_anchored=True),
    # Once a day (15:30): implied vol far above realized (premium-selling / pre-earnings
    # candidates) and unusual option volume (a veto filter for longs). Rows are stocks.
    Job("HIGH_OPT_IMP_VOLAT_OVER_HIST", "15:30", "15:31", 1, CORE, close_anchored=True),
    Job("HOT_BY_OPT_VOLUME", "15:30", "15:31", 1, CORE, close_anchored=True),
]


def due(job: Job, now: datetime, done: set[str]) -> str | None:
    """The slot (``HH:MM``) of ``job`` to record at ``now`` (a naive or aware
    New York time), or None. A slot is due from its time until the next one,
    so a recorder started late doesn't backfill slots it missed."""
    day = now.date()
    if not is_trading_day(day):
        return None
    clock_now = now.replace(tzinfo=None)
    for slot in job.slots(day):
        label = slot.strftime("%H:%M")
        if slot <= clock_now < slot + timedelta(minutes=job.every) and label not in done:
            return label
    return None


def path(folder: str, day: date | str, code: str) -> str:
    return os.path.join(folder, str(day), f"{code}.csv")


def recorded_slots(folder: str, day: date | str, code: str) -> set[str]:
    """Slots already in the file (a restarted recorder doesn't repeat them)."""
    try:
        return {row["slot"] for row in columnar.dict_rows(path(folder, day, code), recording=True)}
    except FileNotFoundError:
        return set()


def append(folder: str, day: date | str, code: str, rows: list[dict]) -> None:
    target = path(folder, day, code)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    new = not os.path.exists(target)
    with open(target, "a", newline="") as f:
        writer = csv.DictWriter(f, FIELDS)
        if new:
            writer.writeheader()
        writer.writerows(rows)


def read(folder: str, day: date | str, code: str) -> dict[str, list[str]]:
    """``{slot: [symbols in rank order]}`` for one recorded scan and day."""
    out: dict[str, list[tuple[int, str]]] = defaultdict(list)
    try:
        for row in columnar.dict_rows(path(folder, day, code), recording=True):
            out[row["slot"]]
            if row["symbol"]:
                out[row["slot"]].append((int(row["rank"]), row["symbol"]))
    except FileNotFoundError:
        return {}
    return {slot: [s for _, s in sorted(rows)] for slot, rows in sorted(out.items())}


def symbols_on(folder: str, day: date | str, codes: list[str] | None = None) -> list[str]:
    """Every symbol any scan (of ``codes``) recorded on ``day``, for fetching
    their bars. The pre-market lists (``_PRE``) count only when named in ``codes``: they would
    add names to the nightly load that nothing reads yet (IB keeps minute bars for years)."""
    seen: dict[str, None] = {}
    folder_day = os.path.join(folder, str(day))
    if not os.path.isdir(folder_day):
        return []
    for name in columnar.names(folder_day, recording=True):
        if name[:-4] in codes if codes else not name[:-4].endswith("_PRE"):
            for symbols in read(folder, day, name[:-4]).values():
                seen.update(dict.fromkeys(symbols))
    return list(seen)


# A list older than this is a gap in the recording (the recorder or IB was down).
TOP_TRADE_RATE_MAX_AGE = 150.0


class ScanNotRecorded(LookupError):
    """No snapshot of the scan had been recorded yet on that day."""


class SimScans:
    """Recorded scans as the simulated backend's ``/watchlist/scan/{code}``: at
    simulated time ``now`` it answers with the day's latest snapshot whose
    recording time (``ts``, when the answer was really known) is at or before
    ``now``. A day or scan never recorded, or a time before the day's first
    snapshot, raises :class:`ScanNotRecorded` rather than answering with an
    empty list, so a backtest can't mistake a gap in the recordings for a
    quiet market. The snapshot is served as recorded, whatever filters the
    caller asks for (the recorder's are in :data:`JOBS`)."""

    def __init__(self, folder: str = SCAN_DIR) -> None:
        self.folder = folder
        self._cache: dict[tuple[str, str], list[tuple[float, list[str]]]] = {}

    def _snapshots(self, day: str, code: str) -> list[tuple[float, list[str]]]:
        key = (day, code)
        if key not in self._cache:
            stamps: dict[str, float] = {}
            try:
                for row in columnar.dict_rows(path(self.folder, day, code), recording=True):
                    stamps.setdefault(row["slot"], float(row["ts"]))
            except FileNotFoundError:
                pass
            ranked = read(self.folder, day, code)
            self._cache[key] = sorted((stamps[slot], ranked[slot]) for slot in ranked)
        return self._cache[key]

    def recent(self, code: str, now: float, max_age: float) -> list[str] | None:
        """The latest snapshot known at ``now``; empty when it is older than
        ``max_age`` or the day's first is still to come; None when that day
        never recorded the scan."""
        day = datetime.fromtimestamp(now, NY).date().isoformat()
        snapshots = self._snapshots(day, code)
        if not snapshots:
            return None
        known = [(ts, symbols) for ts, symbols in snapshots if ts <= now]
        return known[-1][1] if known and now - known[-1][0] <= max_age else []

    def scan(self, code: str, now: float, limit: int = 50) -> list[str]:
        day = datetime.fromtimestamp(now, NY).date().isoformat()
        seen = [symbols for ts, symbols in self._snapshots(day, code) if ts <= now]
        if not seen:
            when = datetime.fromtimestamp(now, NY).strftime("%H:%M")
            raise ScanNotRecorded(f"{code}: no recorded snapshot on {day} by {when}")
        return seen[-1][: max(1, int(limit))]
