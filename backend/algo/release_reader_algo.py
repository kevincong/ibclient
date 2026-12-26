"""Release Reader: Claude reads companies' results as they come out and says which way each stock goes until
the next close; what it takes a side on is traded. Paper accounts only.

The question is in ``backend/agents/release.py``, the orders and limits in ``agents/account.py``, the watch
over stops and last days in ``agents/trader.py``. Four loops work side by side:

  * read: 8-K filings with results (item 2.02), asked for every minute. A stock that trades enough and stands
    1.5 or more of its daily ranges from the last close is read about, the largest move first:
      after the close, 16:05 to 19:50, and before the open, 6:00 to 9:20, as soon as it moved that far with a
      spread of 0.5% at most, looked at again every 10 minutes; at 9:35 the open decides, until 11:00.
  * enter: a side taken with a chance of 54% or more becomes an order, tried for 5 minutes. A stop 3 daily
    ranges away goes with it. Before and after the session: a limit order, then a stop-limit that IB works
    04:00 to 20:00. A stock under the short sale restriction is offered just above the bid.
  * watch: stops, and the close at 15:50 (moved by an early close) of the day the call was about. A position
    3 daily ranges ahead gets its stop 1 range behind its best price.
  * score, after each close: did the calls come true, traded or not?

A call made in the evening is held overnight. From 20:00 to 04:00 IB works no stop. A release costs 5 to 8
cents (real texts counted 2026-12-26, the answer's length estimated); all agents together stop at
AGENT_DAILY_USD ($1) a day. Without Claude access or SEC_USER_AGENT it only watches what it holds, and
doesn't start when that is nothing.

Run (backend must be up):
    python backend/algo/release_reader_algo.py
"""

import asyncio
import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from utils import BACKEND_URL, clock, is_rth, make_logger, now_ny, run_algo

# isort: split
# After ``utils``, which puts backend/ on the path.
from agents import config, score
from agents.account import Holding, Idea, NotNow, may_enter
from agents.events import Event
from agents.inbox import fresh_since
from agents.journal import Journal
from agents.llm import Claude
from agents.loop import Refused, Run
from agents.release import Jump, NotRead, NotYet, Reader, jump, sessions_left
from agents.sec import EVENT, RESULTS, Edgar, Filing
from agents.trader import RETRY_S, Trader

KEY = (
    "agent_releases"  # agent_: paper accounts only, like every program a language model decides in
)
EXCLUDE = frozenset(
    s.strip().upper() for s in os.environ.get("AGENT_EXCLUDE", "").split(",") if s.strip()
)
FROM, UNTIL = time(6, 0), time(11, 0)  # the SEC takes filings from 6:00
OPEN = time(9, 30)  # a release that comes out while the stock trades is another case: not read
CYCLE_S, COLLECT_S, ENTER_S = 15, 60, 5
LOOK_AGAIN = timedelta(minutes=10)
TRIES = 3  # at one release, when the answers or its text fail
MIN_CHANCE = 0.54  # from here on a side pays for its trading
STOP_RANGES = 3.0  # nearer ones cost money on 2,116 past releases, whichever side one took
TRAIL_FROM, TRAIL, TRAIL_STEP = 3.0, 1.0, 0.25  # in daily ranges
ENTER_FOR = timedelta(minutes=5)

log = make_logger(KEY, time_fmt="%m-%d %H:%M:%S")


@dataclass
class Waiting:
    """A release nobody has read yet."""

    filing: Filing
    look_at: datetime
    size: float | None = None  # of the stock's move, once it is worth reading about
    tries: int = 0
    told: bool = False  # why it isn't read yet is in the journal


@dataclass(frozen=True)
class Wanted:
    """A side taken, on its way to an order."""

    idea: Idea
    run: str
    until: datetime


def reading(now: datetime) -> bool:
    """Is it a time to read releases? Only while the answer could be traded."""
    return may_enter(now, True) and now.time() >= FROM and (not is_rth(now) or now.time() < UNTIL)


class ReleaseReader(Trader):
    kind = score.RELEASE

    def __init__(self, claude: Claude | None = None, news: Edgar | None = None) -> None:
        super().__init__(KEY, claude or Claude(Journal()), config.RELEASE_LIMITS, EXCLUDE, log)
        contact = os.environ.get("SEC_USER_AGENT", "")
        self.news = news or (Edgar(contact) if contact and not clock.simulated() else None)
        self.reader = Reader(self.claude, self.backend, log, self.news)
        self._since: datetime | None = None  # what ``_waiting`` and ``_done`` are about
        self._waiting: dict[str, Waiting] = {}  # by symbol
        self._done: set[str] = set()  # symbols
        self._read_before: set[str] = set()  # events read before a restart
        self._collected_at = float("-inf")
        self._wanted: list[Wanted] = []

    async def close(self) -> None:
        await self.backend.aclose()
        if self.news:
            await self.news.aclose()

    async def run(self) -> None:
        if problem := await self.set_up():
            log(f"not started: {problem}")
            return
        held = ", ".join(self.account.book.positions)
        problem = await self.claude.problem((config.TRADER,))
        if self.news is None:
            problem = "SEC_USER_AGENT isn't set"
        if problem and not held:
            log(f"not started: {problem}")
            return
        limits = self.account.limits
        log(
            f"algo running via {BACKEND_URL} | {config.TRADER} reads results releases | "
            f"${limits.position_usd:g} a position, ${limits.risk_usd:g} risk at most, any number of them | "
            f"models up to ${self.claude.cap_usd:g} a day | holding {held or 'nothing'}"
        )
        async with asyncio.TaskGroup() as loops:
            loops.create_task(self.forever("watch", self.watch))
            loops.create_task(self.forever("score", self.score, RETRY_S))
            if problem:
                log(f"read error: {problem}. Only watching {held}")
                return
            loops.create_task(self.forever("read", self.read, RETRY_S))
            loops.create_task(self.forever("enter", self.enter))

    # --- read ---

    async def read(self) -> float:
        now = now_ny()
        if not reading(now) or not await self.backend.market_data_live():
            return CYCLE_S
        if (since := fresh_since(now)) != self._since:
            self._since, self._waiting, self._done = since, {}, set()
            self._read_before = self._read_already(since, now)
            self._collected_at = float("-inf")
        if clock.monotonic() - self._collected_at >= COLLECT_S:
            await self._collect(now, since)
        for one in [x for x in self._waiting.values() if x.size is None and x.look_at <= now]:
            await self._look(one)
        ready = [one for one in self._waiting.values() if one.size is not None]
        if not ready:
            return CYCLE_S
        if self.claude.capped:
            self.once(
                "cap",
                f"paused: ${self.claude.cap_usd:g} spent on models today, {len(ready)} releases unread",
            )
            return CYCLE_S
        return await self._ask(max(ready, key=lambda one: one.size or 0))

    async def _collect(self, now: datetime, since: datetime) -> None:
        """Results since the last session ended, one release a company. What was read before a restart
        isn't paid for again."""
        assert self.news is not None
        opened = datetime.combine(now.date(), OPEN, now.tzinfo)
        for filing in await self.news.filings(since, (EVENT,)):
            event = filing.event
            if RESULTS not in filing.items or (sessions_left(now) == 0 and event.time >= opened):
                continue
            if event.id in self._read_before:
                self._drop(event.symbol)
            if event.symbol in self._done:
                continue
            known = self._waiting.get(event.symbol)
            if known is None or known.filing.event.id != event.id:
                self._waiting[event.symbol] = Waiting(filing, now)
        self._collected_at = clock.monotonic()

    def _read_already(self, since: datetime, now: datetime) -> set[str]:
        """The events of the runs since then. The journal's folders are the real days."""
        days = {datetime.now(now.tzinfo).date()}
        days |= {(since + timedelta(days=n)).date() for n in range((now - since).days + 2)}
        rows = [r for d in days for r in self.claude.journal.read("runs.jsonl", d.isoformat())]
        return {r["event"] for r in rows if r.get("kind") == self.kind}

    async def _look(self, one: Waiting) -> None:
        """Has its stock moved far enough?"""
        event = one.filing.event
        row = {"time": clock.time(), "event": event.id, "symbol": event.symbol}
        row |= {"title": event.title, "out": event.time.isoformat()}
        try:
            found = await jump(self.backend, event.symbol)
        except Exception as e:  # one odd stock must not hold up the others
            row |= e.seen if isinstance(e, NotRead) else {}
            if isinstance(e, NotRead) and not isinstance(e, NotYet):
                self.claude.journal.event(row | {"not_read": str(e)})
                self._drop(event.symbol)
                return
            one.look_at = now_ny() + LOOK_AGAIN
            why = str(e) if isinstance(e, NotYet) else f"{type(e).__name__}: {e}"
            if not one.told:
                self.claude.journal.event(row | {"not_now": why})
            one.told = True
            return
        one.size = found.size
        row |= {"moved": found.size, "gap": found.gap, "price": found.facts.price}
        row |= {"category": found.category}
        self.claude.journal.event(row)

    async def _ask(self, one: Waiting) -> float:
        """Ask about one. The numbers are taken anew: the first of a busy day are long past."""
        assert self.news is not None
        symbol = one.filing.event.symbol
        one.tries += 1
        if one.tries > TRIES:
            log(f"[{symbol}] given up after {TRIES} tries")
            self._drop(symbol)
            return 1
        event = await self.news.read(one.filing)
        try:
            if not event.text:
                raise NotRead("no text in the filing")
            found = await jump(self.backend, symbol)
        except NotYet as e:
            one.size, one.look_at, one.tries = None, now_ny() + LOOK_AGAIN, one.tries - 1
            log(f"[{symbol}] waits: {e}")
            return 1
        except NotRead as e:
            log(f"[{symbol}] not read: {e}")
            self._drop(symbol)
            return 1
        now = now_ny()
        run = await self.reader.read(event, found)
        if run.transient:
            return RETRY_S
        self._drop(symbol)
        self._want(event, run, found, now)
        return 1

    def _drop(self, symbol: str) -> None:
        self._waiting.pop(symbol, None)
        self._done.add(symbol)

    # --- enter ---

    def _want(self, event: Event, run: Run, found: Jump, asked: datetime) -> None:
        if run.outcome != "decided" or run.reason != "take_side":
            return
        said = run.tool_calls[-1]["input"]
        if said["chance"] < MIN_CHANCE:
            log(f"[{event.symbol}] no order: {said['chance']:.0%} doesn't pay for the trading")
            return
        idea = Idea(
            symbol=event.symbol,
            side=1 if said["direction"] == "up" else -1,
            conviction=1.0,
            stop_ranges=STOP_RANGES,
            hold_days=sessions_left(asked),
            facts=found.facts,
            event=event.id,
            wrong_if="",
            patient=True,
        )
        self._wanted.append(Wanted(idea, run.id, now_ny() + ENTER_FOR))

    async def enter(self) -> float:
        for one in list(self._wanted):
            symbol = one.idea.symbol
            row = {"time": clock.time(), "account": self.account.name, "what": "open"}
            row |= {"symbol": symbol, "run": one.run}
            try:
                row |= {"ok": True, **await self.account.enter(one.idea)}
            except Refused as e:
                if isinstance(e, NotNow) and now_ny() < one.until:
                    self.once(symbol, f"[{symbol}] order waits: {e}")
                    continue
                row |= {"ok": False, "why": str(e)}
            except Exception as e:  # nobody knows what became of it: ``watch`` finds out
                row |= {"ok": False, "why": f"{type(e).__name__}: {e}"}
                log(f"[{symbol}] entry error: {row['why']}")
            self._wanted.remove(one)
            if not row["ok"]:
                log(f"[{symbol}] no order: {row['why']}")
            self.claude.journal.order(row)
        return ENTER_S

    # --- watch ---

    async def manage(self, holding: Holding, price: float) -> None:
        """Far ahead, the stop follows the best price. Only in the regular session: outside it single
        trades reach prices nobody else gets."""
        symbol, side, wide = holding.symbol, holding.side, holding.day_range
        if not holding.entry or not wide or side * (price - holding.entry) < TRAIL_FROM * wide:
            return
        level = price - side * TRAIL * wide  # ``watch`` comes back at every new best price
        if side * (level - holding.stop) < TRAIL_STEP * wide:
            return
        try:
            await self.account.tighten(symbol, level)
        except Refused as e:
            self.once(f"trail {symbol}", f"[{symbol}] stop not moved: {e}")


def main() -> None:
    run_algo(ReleaseReader(), log)


if __name__ == "__main__":
    main()
