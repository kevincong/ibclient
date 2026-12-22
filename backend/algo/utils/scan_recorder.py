"""Scan recorder — saves IB market scanner results as they happen.

It places no orders. IB keeps no scanner history, so a universe picked by a
scanner can only be backtested from recordings: on every trading day this
snapshots the scans in ``backtest.scans.JOBS`` (top trade rate's list every
minute, unfiltered as the algo asks it; the day's gap lists,
market-wide stocks in play through ORB's entry window, opening (09:00-09:29) and closing auction
imbalances, halts, the day's top losers / gainers into the close, and once a day
implied-vol-over-historical and hot-by-option-volume), filtered to tradable names (price > $5, average volume
> 1M, market cap > $1B), into ``backend/backtest/data/scans/<NY date>/<CODE>.csv``
(see ``backtest/scans.py``). Scans are cheap (about 0.3 s, no market-data
lines); the busiest minute (15:45) runs 6.

A slot is recorded once, within its interval; a restarted recorder skips
slots already in the file and never backfills ones it missed. A failed scan
is retried on the next check while its slot is still open, so a failed request
costs nothing unless its slot closes unrecorded: that is what the summary reports
as an error ("N slots failed to record"), once per slot. Slots that closed before
the recorder started are not counted (whoever stopped it knows).

Run (backend must be up):
    python backend/algo/utils/scan_recorder.py
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# isort: split
from utils import BackendClient, clock, make_logger, now_ny, run_algo

# isort: split
from backtest import scans

RECORD_DIR = os.environ.get("SREC_DIR", scans.SCAN_DIR)
CHECK_SECONDS = 15
STATUS_SECONDS = 1800

log = make_logger("scan_recorder")


def status_line(snapshots: int, missed: int) -> str:
    """The periodic summary. ``missed`` = slots that closed unrecorded since the
    previous summary (data lost: slots are never backfilled), named only when there
    are some: the dashboard card files any line saying "failed" under errors and the
    Discord notifier alerts on each new one. Failed requests aren't counted: a retry
    within the slot loses nothing (12-02: a request during a 2 s backend restart at
    15:26 was re-recorded at 15:26:17, yet a running total of failed requests alerted
    at 15:50, at 16:20 and every summary after)."""
    line = f"{snapshots} snapshots written"
    return f"{line}, {missed} slots failed to record since the last summary" if missed else line


def query(job: scans.Job) -> dict:
    """``/watchlist/scan`` parameters for a job (``filter`` may repeat)."""
    params = {k: v for k, v in job.params.items() if k != "filter"}
    params["limit"] = job.limit
    if "filter" in job.params:
        params["filter"] = job.params["filter"]
    return params


class ScanRecorder:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log)
        self.dir = RECORD_DIR
        self.done: dict[tuple[str, str], set[str]] = {}  # (day, job name) -> slots
        self.snapshots = 0
        self.failed = 0  # requests that failed (each retried while its slot is open)
        self.missed = 0  # slots that closed unrecorded
        self._missed_reported = 0  # self.missed at the last summary
        self._since: datetime | None = None  # the first check: earlier slots aren't counted
        self._judged: set[tuple[str, str, str]] = set()  # (day, job name, slot) counted as missed
        self._status_at = 0.0

    async def close(self) -> None:
        await self.backend.aclose()

    async def flatten_owned(self) -> None:
        """Nothing to close: the recorder never trades."""

    def _done(self, day: str, code: str) -> set[str]:
        key = (day, code)
        if key not in self.done:
            self.done[key] = scans.recorded_slots(self.dir, day, code)
        return self.done[key]

    async def record(self, job: scans.Job, slot: str) -> bool:
        data = await self.backend.get(f"/watchlist/scan/{job.code}", params=query(job))
        if not data or not data.get("success"):
            self.failed += 1
            return False
        now = now_ny()
        stamp = {"ts": round(now.timestamp(), 1), "ny": now.isoformat(timespec="seconds")}
        symbols = data["data"]["symbols"]
        rows = [{**stamp, "slot": slot, "rank": i, "symbol": s} for i, s in enumerate(symbols)]
        scans.append(
            self.dir,
            now.date(),
            job.name,
            rows or [{**stamp, "slot": slot, "rank": -1, "symbol": ""}],
        )
        self.snapshots += 1
        return True

    async def check(self) -> None:
        now = now_ny()
        day = now.date().isoformat()
        if self._since is None:
            self._since = now.replace(tzinfo=None)
        for job in scans.JOBS:
            done = self._done(day, job.name)
            slot = scans.due(job, now, done)
            if slot and await self.record(job, slot):
                done.add(slot)
            self._count_missed(job, now, done)

    def _count_missed(self, job: scans.Job, now: datetime, done: set[str]) -> None:
        """Count (and log) each slot of today whose interval was open while this
        recorder ran and has closed without a snapshot."""
        if not scans.is_trading_day(now.date()):
            return
        clock_now, since = now.replace(tzinfo=None), self._since
        day = now.date().isoformat()
        for slot in job.slots(now.date()):
            end = slot + timedelta(minutes=job.every)
            label = slot.strftime("%H:%M")
            key = (day, job.name, label)
            if end > clock_now:
                break
            if since is None or end <= since or label in done or key in self._judged:
                continue
            self._judged.add(key)
            self.missed += 1
            log(f"{job.name} {label} not recorded within its slot")

    async def run(self) -> None:
        log(f"recording {len(scans.JOBS)} scans on trading days into {self.dir}")
        while True:
            try:
                await self.check()
            except Exception as e:  # keep recording through a bad check
                log(f"check failed: {type(e).__name__}: {e}")
            mono = clock.monotonic()
            if mono - self._status_at >= STATUS_SECONDS:
                self._status_at = mono
                log(status_line(self.snapshots, self.missed - self._missed_reported))
                self._missed_reported = self.missed
            await asyncio.sleep(CHECK_SECONDS)


def main() -> None:
    run_algo(ScanRecorder(), log)


if __name__ == "__main__":
    main()
