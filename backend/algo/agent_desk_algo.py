"""Agent Desk: Claude studies news about a stock, decides whether to trade it for 1 to 10 trading days,
and looks after the position. Paper accounts only.

The thinking, the limits and the orders are in ``backend/agents`` (see its README). This is the process
that runs them. Two loops work side by side, so that a model that thinks for a minute never holds up a
stop:

  * watch, every 15 s: positions the broker closed (a stop that filled), one stop for each position
    (every minute), a price past a stop that hasn't fired, and positions on their last day, closed at
    15:50 (moved by an early close).
  * think, one thing at a time from 9:35 to 15:45: the next piece of news from the inbox
    (``agents/inbox.py``), else a review of each position, once a day from 10:00.

It doesn't start on a kind of account it has no limits for. Without access to Claude it only watches the
positions it has, and doesn't start when it has none. When it is stopped, its positions keep their stops
at the broker; nobody closes them on their last day until it runs again.

Run (backend must be up):
    python backend/algo/agent_desk_algo.py
"""

import asyncio
import os
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time
from pathlib import Path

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
from agents import config, journal
from agents.account import FIRST_ENTRY, LAST_ENTRY, Account, Book
from agents.desk import Desk
from agents.inbox import Inbox
from agents.journal import Journal
from agents.llm import Claude
from agents.loop import Refused, Run

KEY = "agent_desk"
EXCLUDE = frozenset(
    s.strip().upper() for s in os.environ.get("AGENT_EXCLUDE", "").split(",") if s.strip()
)
WATCH_S, GUARD_S, THINK_S = 15, 60, 10
RETRY_S, RETRY_MAX_S = 60, 900  # after the API didn't answer: 1, 2, 4 ... 15 minutes
REVIEW_AT = time(10, 0)
CLOSE_AT = time(15, 50)
TRIES = 3  # how often one question is paid for when its answers fail

log = make_logger(KEY, time_fmt="%m-%d %H:%M:%S")


class AgentDeskAlgo:
    def __init__(self, claude: Claude | None = None, inbox: Inbox | None = None) -> None:
        self.backend = BackendClient(log, owner=KEY)
        self.claude = claude or Claude(Journal())
        self.inbox = inbox or Inbox(journal.DIR / "inbox")
        self.day = DayState(KEY)
        self._guarded_at = float("-inf")
        self._errors: dict[str, str] = {}
        self._tries: dict[str, int] = {}
        self._unanswered = 0  # calls in a row that never got through
        self._said_capped: date | None = None

    async def close(self) -> None:
        await self.backend.aclose()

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
        if (problem := await self.claude.problem((config.TRADER,))) and not held:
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
            if problem:
                log(f"think error: {problem}. Only watching {held}")
            else:
                loops.create_task(self._forever("think", self._think))

    async def _forever(self, name: str, step: Callable[[], Awaitable[float]]) -> None:
        """``step`` returns the seconds until the next one."""
        while True:
            try:
                pause = await step()
                self._errors.pop(name, None)
            except Exception as e:
                pause, error = WATCH_S, f"{type(e).__name__}: {e}"
                if self._errors.get(name) != error:  # once, not every 15 s while it lasts
                    log(f"{name} error: {error}")
                self._errors[name] = error
            await asyncio.sleep(pause)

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
        event = self.inbox.next(now)
        due = [] if event or now.time() < REVIEW_AT else self._unreviewed(now.date())
        if not event and not due:
            return THINK_S
        if not await self.backend.market_data_live() or self._capped(now):
            return THINK_S

        def ask() -> Awaitable[Run]:
            if event is None:
                return self.desk.review(due[0])
            if event.symbol in self.account.book.positions:
                return self.desk.review(event.symbol, event)
            return self.desk.study(event)

        if not await self._answered(event.id if event else f"review {due[0]} {now:%m-%d}", ask):
            return min(RETRY_S * 2 ** max(self._unanswered - 1, 0), RETRY_MAX_S)
        if event:
            self.inbox.done(event)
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
        except Exception as e:
            log(f"think error: {type(e).__name__}: {e} ({question}{', given up' if last else ''})")
            return last
        if run.transient and run.turns == 1:
            self._tries[question] -= 1
            self._unanswered += 1
            return False
        self._unanswered = 0
        return last or not run.transient

    def _capped(self, now: datetime) -> bool:
        if not self.claude.capped:
            return False
        if self._said_capped != now.date():
            self._said_capped = now.date()
            log(f"paused: ${self.claude.cap_usd:g} spent on models today; the news waits")
        return True

    def _unreviewed(self, today) -> list[str]:
        """Positions not looked at today. One opened today was."""
        seen = self.day.load(today).get("reviewed", [])
        return [
            symbol
            for symbol, h in self.account.book.positions.items()
            if symbol not in seen and h.opened[:10] < today.isoformat()
        ]

    def _reviewed(self, symbol: str, today) -> None:
        seen = self.day.load(today).get("reviewed", [])
        self.day.save(today, reviewed=[*seen, symbol])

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
