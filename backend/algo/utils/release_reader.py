"""Release Reader: each morning Claude reads the results releases whose stocks opened far from yesterday's
close and says which way each goes until today's close. It places no orders: the answers are written down
and scored, to find out whether reading the release tells what the price doesn't (backend/agents/release.py).

  * 9:35: the 8-K filings with results (item 2.02) since yesterday 15:45, from the SEC. Each stock is
    measured; what trades enough and opened 1.5 or more of its daily ranges away is read.
  * then one after the other, the largest gap first, until 11:00 or until the day's money is spent
    (AGENT_DAILY_USD, $1, shared with every other agent).
  * after the close: did the calls come true? `scripts/agent_scores.py` tells it all.

A release costs 5 to 8 cents (real texts counted 2026-12-26, the answer's length estimated), so $1 is
enough for 12 to 20 of them. Without Claude access or SEC_USER_AGENT it doesn't start.

Run (backend must be up):
    python backend/algo/utils/release_reader.py
"""

import asyncio
import os
import sys
from datetime import date, datetime, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import BACKEND_URL, BackendClient, clock, is_rth, make_logger, now_ny, run_algo

# isort: split
# After ``utils``, which puts backend/ on the path.
from agents import config, score
from agents.inbox import fresh_since
from agents.journal import Journal
from agents.llm import Claude
from agents.release import KIND, Jump, Reader, jump
from agents.sec import EVENT, RESULTS, Edgar, Filing

KEY = (
    "agent_releases"  # agent_: paper accounts only, like every program a language model decides in
)
FROM, UNTIL = time(9, 35), time(11, 0)
OPEN = time(9, 30)  # a release after it is another case: the stock was trading
CYCLE_S, SCORE_S, RETRY_S = 15, 300, 60
TRIES = 3  # at one release, when the answers fail

log = make_logger(KEY, time_fmt="%m-%d %H:%M:%S")


class ReleaseReader:
    def __init__(self, claude: Claude | None = None, news: Edgar | None = None) -> None:
        self.backend = BackendClient(log, owner=KEY)
        self.claude = claude or Claude(Journal())
        contact = os.environ.get("SEC_USER_AGENT", "")
        self.news = news or (Edgar(contact) if contact else None)
        self.reader = Reader(self.claude, self.backend, log)
        self._listed: date | None = None  # the day whose releases are in ``_left``
        self._left: list[tuple[Filing, Jump]] = []  # still to be read, the largest gap first
        self._tries: dict[str, int] = {}
        self._scored: date | None = None
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()
        if self.news:
            await self.news.aclose()

    async def run(self) -> None:
        if self.news is None:
            log("not started: SEC_USER_AGENT isn't set")
            return
        if problem := await self.claude.problem((config.TRADER,)):
            log(f"not started: {problem}")
            return
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | {config.TRADER} reads results releases {FROM:%H:%M}-"
            f"{UNTIL:%H:%M}, places no orders | models up to ${self.claude.cap_usd:g} a day"
        )
        while self._running:
            pause: float = CYCLE_S
            try:
                pause = await self._cycle()
            except Exception as e:
                log(f"cycle error: {type(e).__name__}: {e}")
                pause = RETRY_S
            await asyncio.sleep(pause)

    async def _cycle(self) -> float:
        now = now_ny()
        if not is_rth(now):
            await self._score(now)
            return SCORE_S if now.time() > UNTIL else CYCLE_S
        if not FROM <= now.time() < UNTIL:
            return CYCLE_S
        if self._listed != now.date():
            if not await self.backend.market_data_live():
                return CYCLE_S
            self._left = await self._list(now)
            self._listed = now.date()
        if not self._left:
            return CYCLE_S
        if self.claude.capped:
            log(
                f"paused: ${self.claude.cap_usd:g} spent on models today, {len(self._left)} releases unread"
            )
            self._left = []
            return CYCLE_S
        await self._read(self._left[0][0])
        return 1

    async def _list(self, now: datetime) -> list[tuple[Filing, Jump]]:
        """Today's releases worth reading. What was read before a restart isn't paid for again."""
        assert self.news is not None
        journal, opened = self.claude.journal, datetime.combine(now.date(), OPEN, now.tzinfo)
        day = datetime.now(now.tzinfo).date().isoformat()  # the journal's folder is the real day
        read = {r["event"] for r in journal.read("runs.jsonl", day) if r.get("kind") == KIND}
        filings = await self.news.filings(fresh_since(now), (EVENT,))
        latest = {
            f.event.symbol: f for f in filings if RESULTS in f.items and f.event.time < opened
        }
        left = []
        for symbol, filing in latest.items():
            if filing.event.id in read:
                continue
            row = {"time": clock.time(), "event": filing.event.id, "symbol": symbol}
            row |= {"title": filing.event.title, "out": filing.event.time.isoformat()}
            try:
                found = await jump(self.backend, symbol)
            except Exception as e:  # one odd stock must not hold up the others
                found = f"{type(e).__name__}: {e}"
            if isinstance(found, str):
                journal.event(row | {"not_read": found})
            else:
                journal.event(
                    row | {"moved": found.size, "gap": found.gap, "price": found.facts.price}
                )
                left.append((filing, found))
        left.sort(key=lambda x: -x[1].size)
        log(
            f"{len(latest)} companies reported since yesterday's close, {len(left)} opened far from it"
        )
        return left

    async def _read(self, filing: Filing) -> None:
        """Ask about one. The numbers are taken anew: the first of a busy day are long past."""
        assert self.news is not None
        event = filing.event
        self._tries[event.id] = self._tries.get(event.id, 0) + 1
        event = await self.news.read(filing)
        found = await jump(self.backend, event.symbol) if event.text else "no text in the filing"
        if isinstance(found, str):
            log(f"[{event.symbol}] not read: {found}")
            self._done(filing)
            return
        run = await self.reader.read(event, found)
        if not run.transient or self._tries[event.id] >= TRIES:
            self._done(filing)
        else:
            await asyncio.sleep(RETRY_S)

    def _done(self, filing: Filing) -> None:
        self._left = [x for x in self._left if x[0] is not filing]

    async def _score(self, now: datetime) -> None:
        """Once after each trading day: what became of the calls?"""
        if (over := score.last_day_over(now)) == self._scored:
            return
        added = await score.catch_up(self.claude.journal, self.backend, over)
        if n := sum(row["kind"] == KIND for row in added):
            rows = self.claude.journal.all("scores.jsonl")
            log(f"calls that ended: {n} more. {score.in_short(rows, KIND)}")
        self._scored = over


def main() -> None:
    run_algo(ReleaseReader(), log)


if __name__ == "__main__":
    main()
