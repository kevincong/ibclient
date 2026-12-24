"""Agent Desk: Claude studies news about a stock, decides whether to trade it for 1 to 10 trading days,
and looks after the position. Paper accounts only.

The thinking, the limits and the orders are in ``backend/agents`` (see its README). This is the process
that runs them. Four loops work side by side, so that a model that thinks for a minute never holds up a
stop:

  * collect, every minute from 6:00 to 22:00: new 8-K filings of listed companies go to the inbox.

  * watch, every 15 s: positions the broker closed (a stop that filled), one stop for each position
    (every minute), a price past a stop that hasn't fired, and positions on their last day, closed at
    15:50 (moved by an early close).
  * think, one thing at a time from 9:35 to 15:45: news about a position, else news about the stock that
    moved most on it, else a review of each position, once a day from 10:00.
  * score, once after each close: which forecasts are over, and did they come true?

It doesn't start on a kind of account it has no limits for. Without access to Claude it only watches the
positions it has, and doesn't start when it has none. When it is stopped, its positions keep their stops
at the broker; nobody closes them on their last day until it runs again. Without ``SEC_USER_AGENT`` (a
name and an address, which the SEC asks automated programs for) it collects no news.

Run (backend must be up):
    python backend/algo/agent_desk_algo.py
"""

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

import httpx

from utils import (
    BACKEND_URL,
    BackendClient,
    clock,
    close_shifted,
    is_rth,
    make_logger,
    now_ny,
    run_algo,
    run_logger,
)
from utils.day_state import DayState

# isort: split
# After ``utils``, which puts backend/ on the path.
from agents import config, journal, score
from agents.account import FIRST_ENTRY, LAST_ENTRY, Account, Book, NotNow
from agents.desk import Desk
from agents.events import Event
from agents.inbox import Inbox, fresh_since
from agents.journal import Journal
from agents.llm import Claude
from agents.loop import Refused, Run
from agents.sec import Edgar

KEY = "agent_desk"
EXCLUDE = frozenset(
    s.strip().upper() for s in os.environ.get("AGENT_EXCLUDE", "").split(",") if s.strip()
)
WATCH_S, GUARD_S, THINK_S, COLLECT_S, SCORE_S = 15, 60, 10, 60, 300
RETRY_S, RETRY_MAX_S = 60, 900  # after the API didn't answer: 1, 2, 4 ... 15 minutes
REVIEW_AT = time(10, 0)
CLOSE_AT = time(15, 50)
TRIES = 3  # how often one question is paid for when its answers fail, and a filing is asked for
LOOK_AGAIN = timedelta(minutes=15)  # at a stock that can't be traded just now
RELISTED = timedelta(minutes=30)  # a filing may show in the feed this long after it was accepted

log = make_logger(KEY, time_fmt="%m-%d %H:%M:%S")


class AgentDeskAlgo:
    def __init__(
        self, claude: Claude | None = None, inbox: Inbox | None = None, news: Edgar | None = None
    ) -> None:
        self.backend = BackendClient(log, owner=KEY)
        self.claude = claude or Claude(Journal())
        self.inbox = inbox or Inbox(journal.DIR.with_name("agent_inbox"))
        self.day = DayState(KEY)
        contact = os.environ.get("SEC_USER_AGENT", "")
        self.news = news or (Edgar(contact) if contact and not clock.simulated() else None)
        self._collected = fresh_since(now_ny())  # everything accepted before is in the inbox
        self._guarded_at = float("-inf")
        self._scored: date | None = None  # the last trading day whose forecasts were looked at
        self._said: dict[str, tuple] = {}
        self._tries: dict[str, int] = {}
        self._unanswered = 0  # calls in a row that never got through
        self._moved: dict[str, float] = {}  # by event: how far its stock moved, in daily ranges
        self._later: dict[str, datetime] = {}  # when to try again, by event or by stock to review

    async def close(self) -> None:
        await self.backend.aclose()
        if self.news:
            await self.news.aclose()

    async def _setup(self) -> str | None:
        """Get the account ready. Returns why it can't."""
        health = await self.backend.get("/health") or {}
        mode = health.get("mode")
        if not mode:
            return "the backend isn't connected to TWS"
        limits = config.TRADE_LIMITS.get(mode)
        if limits is None:
            return f"there are no limits for a {mode} account (agents/config.py)"
        book = Book(Path(run_logger.LOG_DIR) / f"{KEY}.book.json")
        self.account = Account(mode, self.backend, mode, limits, book, EXCLUDE, log)
        self.desk = Desk(self.claude, [self.account], log)
        return None

    async def run(self) -> None:
        if problem := await self._setup():
            log(f"not started: {problem}")
            return
        held = ", ".join(self.account.book.positions)
        if (problem := await self.claude.problem((config.TRIAGE, config.TRADER))) and not held:
            log(f"not started: {problem}")
            return
        limits = self.account.limits
        log(
            f"algo running via {BACKEND_URL} | {config.TRADER} | ${limits.risk_usd:g} risk, "
            f"${limits.position_usd:g} a position, {limits.positions} positions | models up to "
            f"${self.claude.cap_usd:g} a day | holding {held or 'nothing'}"
        )
        async with asyncio.TaskGroup() as loops:
            loops.create_task(self._forever("watch", self._watch))
            loops.create_task(self._forever("score", self._score, RETRY_MAX_S))
            if problem:
                log(f"think error: {problem}. Only watching {held}")
                return
            loops.create_task(self._forever("think", self._think))
            if self.news:
                loops.create_task(self._forever("collect", self._collect, RETRY_MAX_S))
            else:
                log("no news is collected: SEC_USER_AGENT isn't set")

    async def _forever(
        self, name: str, step: Callable[[], Awaitable[float]], after_error: float = WATCH_S
    ) -> None:
        """``step`` returns the seconds until the next one."""
        while True:
            try:
                pause = await step()
                self._said.pop(name, None)
            except Exception as e:
                pause = after_error
                self._once(name, f"{name} error: {type(e).__name__}: {e}")
            await asyncio.sleep(pause)

    def _once(self, topic: str, text: str) -> None:
        """Log it, unless it was the last thing said on this topic today."""
        said = (now_ny().date(), text)
        if self._said.get(topic) != said:
            self._said[topic] = said
            log(text)

    # --- collect ---

    async def _collect(self) -> float:
        """New filings into the inbox. EDGAR takes them from 6:00 to 22:00 on weekdays."""
        now = now_ny()
        if self.news is None or now.weekday() > 4 or not time(6) <= now.time() < time(22, 10):
            return COLLECT_S
        missed = in_a_row = 0
        for filing in await self.news.filings(max(fresh_since(now), self._collected)):
            event = filing.event
            if event.symbol in EXCLUDE or self.inbox.knows(event):
                continue
            if self._tries.get(event.id, 0) >= TRIES:
                continue
            try:
                event = await self.news.read(filing)
                if event.text:
                    self.inbox.put(event)
                else:  # only pictures or a PDF: nothing to read
                    self._tries[event.id] = TRIES
                in_a_row = 0
            except httpx.HTTPError:
                self._tries[event.id] = self._tries.get(event.id, 0) + 1
                missed, in_a_row = missed + 1, in_a_row + 1
                if in_a_row >= TRIES:  # not this filing: the SEC, or our connection
                    raise
        if not missed:
            self._collected = now - RELISTED
        return COLLECT_S

    # --- watch ---

    async def _watch(self) -> float:
        account, now = self.account, now_ny()
        await account.sync()
        bare = any(h.stop_id is None for h in account.book.positions.values())
        if bare or clock.monotonic() - self._guarded_at >= GUARD_S:
            await account.guard()
            self._guarded_at = clock.monotonic()
        if not is_rth(now):
            return WATCH_S
        today, late = now.date().isoformat(), now.time() >= close_shifted(CLOSE_AT, now)
        for symbol, holding in list(account.book.positions.items()):
            if holding.close_by < today or (holding.close_by == today and late):
                await self._close(symbol, "last day")
                continue
            price = await self.backend.price(symbol)
            if price and await self.backend.stop_failed(symbol, holding.side, holding.stop, price):
                await self._close(symbol, "its stop didn't fire")
        return WATCH_S

    async def _close(self, symbol: str, why: str) -> None:
        try:
            await self.account.close(symbol, why)
        except Refused as e:
            log(f"[{symbol}] close ({why}) not done, tried again next time: {e}")

    # --- think ---

    async def _think(self) -> float:
        """One run of the model, if there is something to ask."""
        now = now_ny()
        if not is_rth(now) or not FIRST_ENTRY <= now.time() < close_shifted(LAST_ENTRY, now):
            return THINK_S
        if not await self.backend.market_data_live() or self._capped():
            return THINK_S
        event = await self._pick(now)
        due = [] if event or now.time() < REVIEW_AT else self._unreviewed(now)
        if not event and not due:
            return THINK_S

        def ask() -> Awaitable[Run]:
            if event is None:
                return self.desk.review(due[0])
            if event.symbol in self.account.book.positions:
                return self.desk.review(event.symbol, event)
            return self.desk.study(event)

        try:
            if not await self._answered(event.id if event else f"review {due[0]} {now:%m-%d}", ask):
                return min(RETRY_S * 2 ** max(self._unanswered - 1, 0), RETRY_MAX_S)
        except NotNow as e:  # soon for a stock it holds; the others go on meanwhile
            symbol, what = (event.symbol, event.id) if event else (due[0], due[0])
            held = symbol in self.account.book.positions
            self._later[what] = now + (timedelta(seconds=RETRY_S) if held else LOOK_AGAIN)
            self._moved.pop(what, None)
            self._once(what, f"[{symbol}] waits: {e}")
            return 1
        if event:
            self.inbox.aside(event)
        else:
            self._reviewed(due[0], now.date())
        return 1  # there may be more

    async def _answered(self, question: str, ask: Callable[[], Awaitable[Run]]) -> bool:
        """False: ask again after a pause. A question is paid for TRIES times at most, whatever goes
        wrong (news that can't be filed away, say). Calls that never got through cost nothing: an API
        that is down for an hour, or a sign-in that ended, loses no news."""
        if self._tries.get(question, 0) >= TRIES:
            return True
        self._tries[question] = self._tries.get(question, 0) + 1
        last = self._tries[question] >= TRIES
        try:
            run = await ask()
        except NotNow:  # nothing was paid for
            self._tries[question] -= 1
            raise
        except Exception as e:
            log(f"think error: {type(e).__name__}: {e} ({question}{', given up' if last else ''})")
            return last
        if run.transient and run.turns == 1:
            self._tries[question] -= 1
            self._unanswered += 1
            return False
        self._unanswered = 0
        return last or not run.transient

    async def _pick(self, now: datetime) -> Event | None:
        """The next piece of news to study: about a position, else about the stock that moved most since
        the last close, in daily ranges: only the first few studies of a day can lead to a position."""
        waiting = [e for e in self.inbox.waiting(now) if self._later.get(e.id, now) <= now]
        for event in waiting:
            if event.symbol in self.account.book.positions:
                return event
        if not waiting:
            return None
        try:
            await self.account.room()
        except Refused as e:  # no position can be opened, so nothing is worth a study
            self._once("room", f"news waits ({len(waiting)}): {e}")
            return None
        new = [event for event in waiting if event.id not in self._moved]
        for event in new:
            await self._look(event, now)
        ready = [event for event in waiting if event.id in self._moved]
        if new:
            log(f"looked at the stocks of {len(new)} filings: {len(ready)} to study")
        return max(ready, key=lambda event: self._moved[event.id], default=None)

    async def _look(self, event: Event, now: datetime) -> None:
        """Can its stock be traded, and how far did it move?"""
        row = {"time": clock.time(), "event": event.id, "symbol": event.symbol}
        row |= {"title": event.title, "out": event.time.isoformat()}
        try:
            facts = await self.account.screen(event.symbol)
            self._moved[event.id] = facts.moved
            row |= {"moved": facts.moved, **asdict(facts)}
        except NotNow as e:
            self._later[event.id] = now + LOOK_AGAIN
            row["not_now"] = str(e)
        except Refused as e:
            self.inbox.aside(event, "not_traded")
            row["not_traded"] = str(e)
        except Exception as e:  # one odd stock must not hold up the others
            self._later[event.id] = now + LOOK_AGAIN
            row["not_now"] = f"{type(e).__name__}: {e}"
            self._once("look", f"[{event.symbol}] look error: {row['not_now']}")
        self.claude.journal.event(row)

    def _capped(self) -> bool:
        if self.claude.capped:
            self._once("cap", f"paused: ${self.claude.cap_usd:g} spent on models today")
        return self.claude.capped

    def _unreviewed(self, now: datetime) -> list[str]:
        """Positions not looked at today. One opened today was."""
        today = now.date()
        seen = self.day.load(today).get("reviewed", [])
        return [
            symbol
            for symbol, h in self.account.book.positions.items()
            if symbol not in seen
            and h.opened[:10] < today.isoformat()
            and self._later.get(symbol, now) <= now
        ]

    def _reviewed(self, symbol: str, today) -> None:
        seen = self.day.load(today).get("reviewed", [])
        self.day.save(today, reviewed=[*seen, symbol])

    # --- score ---

    async def _score(self) -> float:
        """Once after each trading day: which forecasts are over, and did they come true?"""
        now = now_ny()
        if is_rth(now) or (over := score.last_day_over(now)) == self._scored:
            return SCORE_S
        records = self.claude.journal
        added = await score.catch_up(records, self.backend, over)
        if n := sum(row["kind"] == "study" for row in added):
            log(f"forecasts that ended: {n} more. {score.in_short(records.all('scores.jsonl'))}")
        self._scored = over
        return SCORE_S

    # --- stop and flatten (utils.runtime) ---

    async def flatten_owned(self) -> None:
        if hasattr(self, "account"):
            await self.account.flatten()

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        await self.account.guard()
        book = self.account.book.positions
        return {
            s: f"stop at {book[s].stop:.2f}" if s in book and book[s].stop_id else None
            for s in held
        }


def main() -> None:
    run_algo(AgentDeskAlgo(), log)


if __name__ == "__main__":
    main()
