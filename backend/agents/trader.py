"""What every program that trades for an agent does besides thinking: get its account ready, look after
the positions (stops, last days), measure the forecasts, and close everything when asked to.

A ``Trader`` runs its loops side by side (``forever``), so that a model that thinks for a minute never
holds up a stop. It needs no model for what is in here.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, time
from pathlib import Path

from agents import score
from agents.account import Account, Book, Holding, is_open
from agents.config import TradeLimits
from agents.llm import Claude
from agents.loop import Refused
from app.core import clock
from app.core.market_calendar import close_shifted, is_rth, now_ny
from utils import BackendClient, run_logger

WATCH_S, GUARD_S, SCORE_S = 15, 60, 300
RETRY_S, RETRY_MAX_S = 60, 900
CLOSE_AT = time(15, 50)  # on a position's last day; moves with an early close


class Trader:
    kind = score.STUDY  # its forecasts in the journal

    def __init__(
        self,
        key: str,
        claude: Claude,
        limits: Mapping[str, TradeLimits],
        excluded: frozenset[str],
        log: Callable[[str], None],
    ) -> None:
        self.key, self.claude, self.log = key, claude, log
        self.backend = BackendClient(log, owner=key)
        self._limits, self._excluded = limits, excluded
        self._guarded_at = float("-inf")
        self._scored: date | None = None  # the last trading day whose forecasts were looked at
        self._said: dict[str, tuple] = {}

    async def set_up(self) -> str | None:
        """Get the account ready. Returns why it can't."""
        health = await self.backend.get("/health") or {}
        mode = health.get("mode")
        if not mode:
            return "the backend isn't connected to TWS"
        limits = self._limits.get(mode)
        if limits is None:
            return f"there are no limits for a {mode} account (agents/config.py)"
        book = Book(Path(run_logger.LOG_DIR) / f"{self.key}.book.json")
        self.account = Account(mode, self.backend, mode, limits, book, self._excluded, self.log)
        return None

    async def forever(
        self, name: str, step: Callable[[], Awaitable[float]], after_error: float = WATCH_S
    ) -> None:
        """``step`` returns the seconds until the next one."""
        while True:
            try:
                pause = await step()
                self._said.pop(name, None)
            except Exception as e:
                pause = after_error
                self.once(name, f"{name} error: {type(e).__name__}: {e}")
            await asyncio.sleep(pause)

    def once(self, topic: str, text: str) -> None:
        """Log it, unless it was the last thing said on this topic today."""
        said = (now_ny().date(), text)
        if self._said.get(topic) != said:
            self._said[topic] = said
            self.log(text)

    # --- the positions ---

    async def watch(self) -> float:
        account, now = self.account, now_ny()
        await account.sync()
        bare = any(h.stop_id is None for h in account.book.positions.values())
        if bare or clock.monotonic() - self._guarded_at >= GUARD_S:
            await account.guard()
            self._guarded_at = clock.monotonic()
        if not is_open(now, account.limits.extended):
            return WATCH_S
        today, late = now.date().isoformat(), now.time() >= close_shifted(CLOSE_AT, now)
        for symbol, holding in list(account.book.positions.items()):
            if holding.close_by < today or (holding.close_by == today and late):
                await self._close(symbol, "last day")
                continue
            price = await self.backend.price(symbol)
            if price and await self.backend.stop_failed(symbol, holding.side, holding.stop, price):
                await self._close(symbol, "its stop didn't fire")
            elif price and is_rth(now):
                await self.manage(holding, price)
        return WATCH_S

    async def manage(self, holding: Holding, price: float) -> None:
        """Every 15 s of the regular session, for a position whose stop holds."""

    async def _close(self, symbol: str, why: str) -> None:
        try:
            await self.account.close(symbol, why)
        except Refused as e:
            self.log(f"[{symbol}] close ({why}) not done, tried again next time: {e}")

    # --- did its forecasts come true? ---

    async def score(self) -> float:
        """Once after each trading day: which forecasts are over?"""
        now = now_ny()
        if is_rth(now) or (over := score.last_day_over(now)) == self._scored:
            return SCORE_S
        records = self.claude.journal
        added = await score.catch_up(records, self.backend, over)
        if n := sum(row["kind"] == self.kind for row in added):
            said = score.in_short(records.all("scores.jsonl"), self.kind)
            self.log(f"forecasts that ended: {n} more. {said}")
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
