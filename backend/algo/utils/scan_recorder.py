"""Scan recorder — saves IB market scanner results as they happen.

It places no orders. IB keeps no scanner history, so a universe picked by a
scanner can only be backtested from recordings: on every trading day this
snapshots the scans in ``backtest.scans.JOBS`` (top trade rate's list every
minute, unfiltered as the algo asks it; the day's gap lists,
market-wide stocks in play through ORB's entry window, closing auction
imbalances, halts), filtered to tradable names (price > $5, average volume
> 1M, market cap > $1B), into ``backend/backtest/data/scans/<NY date>/<CODE>.csv``
(see ``backtest/scans.py``). Scans are cheap (about 0.3 s, no market-data
lines); the busiest minute runs 5.

A slot is recorded once, within its interval; a restarted recorder skips
slots already in the file and never backfills ones it missed. A failed scan
is retried on the next check while its slot is still open.

Run (backend must be up):
    python backend/algo/utils/scan_recorder.py
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# isort: split
from utils import BackendClient, clock, make_logger, now_ny, run_algo

# isort: split
from backtest import scans

RECORD_DIR = os.environ.get("SREC_DIR", scans.SCAN_DIR)
CHECK_SECONDS = 15
STATUS_SECONDS = 1800

log = make_logger("scan_recorder")


def status_line(snapshots: int, failed: int) -> str:
    """The periodic summary. ``failed`` = scans failed since the previous summary,
    named only when there are some: the dashboard card files any line saying
    "failed" under errors, and the Discord notifier alerts on each new one, so a
    running total would re-alert on one old failure every summary until the
    process restarts (12-02: a 15:26 request during a backend restart alerted at
    15:50 and again at 16:20)."""
    line = f"{snapshots} snapshots written"
    return f"{line}, {failed} scans failed since the last summary" if failed else line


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
        self.done: dict[tuple[str, str], set[str]] = {}  # (day, code) -> slots
        self.snapshots = 0
        self.failed = 0
        self._failed_reported = 0  # self.failed at the last summary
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
            job.code,
            rows or [{**stamp, "slot": slot, "rank": -1, "symbol": ""}],
        )
        self.snapshots += 1
        return True

    async def check(self) -> None:
        now = now_ny()
        day = now.date().isoformat()
        for job in scans.JOBS:
            done = self._done(day, job.code)
            slot = scans.due(job, now, done)
            if slot and await self.record(job, slot):
                done.add(slot)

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
                log(status_line(self.snapshots, self.failed - self._failed_reported))
                self._failed_reported = self.failed
            await asyncio.sleep(CHECK_SECONDS)


def main() -> None:
    run_algo(ScanRecorder(), log)


if __name__ == "__main__":
    main()
