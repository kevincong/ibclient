"""Reading results releases: a company reported and its stock jumped, after the close, before the open or at
it. Which way does it go from there until the next close? The answers are written down and scored
(``score.py``); ``algo/release_reader_algo.py`` trades them.

Why these: over 2023 to 2025 neither the gap nor the first two hours told which way such a stock went on,
while it moved several percent. If the text tells it, it has to show here.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any, Literal

from pydantic import BaseModel, Field

from agents.account import (
    EXCHANGES,
    STOCK_TYPES,
    Facts,
    background,
    facts,
    iso_day,
    sessions_over,
    trading_day_after,
)
from agents.desk import as_news, ask
from agents.events import Event
from agents.llm import Claude
from agents.loop import Run, Tool
from agents.score import MARKET
from agents.score import RELEASE as KIND  # its runs and forecasts in the journal
from app.core import clock
from app.core.market_calendar import close_shifted, is_rth, now_ny
from utils import BackendClient

MAX_TEXT = 16_000  # characters of a release: the outlook often follows the first tables
MIN_GAP = (
    1.5  # from the last close to the open, or to the price outside the session, in daily ranges
)
MAX_SPREAD_EXT = 0.005  # outside the session: with a wider one the price says little yet
# A stock one could trade: its price, and the dollars that change hands a day.
MIN_PRICE = 5.0
MIN_DOLLARS = 20e6


class Call(BaseModel):
    direction: Literal["up", "down"] = Field(
        description="Where the stock goes from now to the close you are asked about, next to the market"
    )
    chance: float = Field(
        ge=0.5, le=1, description="Chance that it beats the market in that direction"
    )
    results: Literal["better", "in line", "worse", "unclear"] = Field(
        description="Against what the company led to expect and the same quarter a year ago"
    )
    outlook: Literal["raised", "confirmed", "lowered", "none given"]
    scope: Literal["this company", "its industry", "both"] = Field(
        description="What the news is about"
    )
    reason: str = Field(
        description="What the price gets wrong, or why you can't tell; two sentences"
    )


@dataclass(frozen=True)
class Jump:
    """A stock after its release, measured just before the model is asked."""

    facts: Facts
    gap: float  # from the last close to the open; outside the session, to the price now
    since_open: float | None  # None outside the session

    @property
    def size(self) -> float:
        """The gap in average daily ranges, up or down."""
        f = self.facts
        return abs(self.gap) * (f.price / (1 + f.today)) / f.day_range


class NotYet(Exception):
    """Why a stock isn't worth reading about at this moment; it may be later."""


def sessions_left(now: datetime) -> int:
    """Trading days until the close a call is about: today's, or after it the next one."""
    return 0 if now.time() < close_shifted(time(16), now) else 1


async def jump(backend: BackendClient, symbol: str) -> Jump | str:
    """The stock's numbers, or why it is never read. Raises ``NotYet``."""
    info = await backend.contract_info(symbol, unknown={}) or {}
    if info.get("stockType") not in STOCK_TYPES or info.get("primaryExchange") not in EXCHANGES:
        return "not a listed company stock"
    if (now := await facts(backend, symbol)) is None:
        raise NotYet("no current price")
    if now.price < MIN_PRICE:
        return f"costs less than ${MIN_PRICE:g}"
    bars = await backend.history(symbol, "1 day", "2 M", use_rth=True)
    moment = now_ny()
    past = sessions_over(bars, moment)[-20:]  # never empty: ``facts`` found 15
    if sum(b["close"] * (b.get("volume") or 0) for b in past) / len(past) < MIN_DOLLARS:
        return f"less than ${MIN_DOLLARS / 1e6:g}M traded a day"
    if is_rth(moment):
        today = moment.date().isoformat()
        first = next((b for b in bars if iso_day(b["date"]) == today), None)
        if first is None or not first.get("open"):
            raise NotYet("no opening price")
        found = Jump(now, first["open"] / past[-1]["close"] - 1, now.price / first["open"] - 1)
    else:
        found = Jump(now, now.today, None)
        if now.spread > MAX_SPREAD_EXT:
            raise NotYet(f"a spread of {now.spread:.1%}")
    if found.size < MIN_GAP:
        small = f"gap of {found.size:.1f} daily ranges only"
        if is_rth(moment):  # it won't open again
            return small
        raise NotYet(small)
    return found


@dataclass
class Reader:
    claude: Claude
    backend: BackendClient
    log: Callable[[str], None] = print

    async def read(self, event: Event, found: Jump) -> Run:
        """Ask about one release and write the answer down with the prices of this moment."""
        asked = now_ny()

        async def noted(a: Call) -> str:
            return "Noted."

        tools = [
            Tool("take_side", "The price at this moment is wrong, and you can say why.", Call, noted, ends=True),
            Tool("stay_out", "You can't say what the price gets wrong. Give your best guess.", Call, noted, ends=True),
        ]  # fmt: skip
        market = await facts(self.backend, MARKET)
        prompt = f"{as_news(event, MAX_TEXT)}\n\n{await self._numbers(event.symbol, found, market)}"
        run = await ask(
            self.claude, self.log, KIND, event.symbol, prompt, tools, {"event": event.id}
        )
        if run.outcome == "decided":
            self._note(event, found, market, run, asked)
        return run

    async def _numbers(self, symbol: str, found: Jump, market: Facts | None) -> str:
        f, now = found.facts, now_ny()
        close = trading_day_after(now.date(), sessions_left(now))
        ranges = f"{found.size:.1f} times its average daily range"
        if found.since_open is None:
            when = "after the close" if sessions_left(now) else "before the open"
            moved = [
                f"- price {f.price:.2f}, {found.gap:+.1%} from the last close, {ranges}. This is trading "
                f"{when}: few orders, and most of the market hasn't answered yet"
            ]
        else:
            moved = [
                f"- opened {found.gap:+.1%} from the last close, {ranges}",
                f"- price {f.price:.2f}, {found.since_open:+.1%} since the open",
            ]
        lines = [
            f"Say where {symbol} goes until the close of {close:%A %Y-%m-%d}.",
            f"{symbol} now ({now:%A %Y-%m-%d %H:%M} New York time):",
            *moved,
            f"- average daily range {f.day_range / f.price:.1%} of the price; the five sessions before {f.week:+.1%}",
            *(f"- {line}" for line in await background(self.backend, symbol)),
        ]
        if market:
            lines.append(f"- the market ({MARKET}): today {market.today:+.1%}")
        return "\n".join([*lines, *await self._reported(symbol)])

    async def _reported(self, symbol: str) -> list[str]:
        """The quarters before this release: the text itself tells only what the company chose to compare."""
        known: dict[str, Any] = await self.backend.fundamentals(symbol, quarters=5) or {}
        rows = [
            f"- quarter to {q['end']}: "
            + ", ".join(
                f"{name} {_money(q[key])}"
                for name, key in (("revenue", "revenue"), ("net income", "net_income"), ("operating cash flow", "operating_cash"))
                if q.get(key) is not None
            )
            for q in known.get("quarters") or []
        ]  # fmt: skip
        return ["Reported to the SEC before this release:", *rows] if rows else []

    def _note(
        self, event: Event, found: Jump, market: Facts | None, run: Run, asked: datetime
    ) -> None:
        said, f = run.tool_calls[-1]["input"], found.facts
        self.claude.journal.forecast(
            {
                "time": clock.time(),
                "run": run.id,
                "kind": KIND,
                "event": event.id,
                "symbol": event.symbol,
                "said": run.reason,
                "days": sessions_left(asked),
                "session": "RTH" if is_rth(asked) else "EXT",
                "side": 1 if said["direction"] == "up" else -1,
                "chance": said["chance"],
                "results": said["results"],
                "outlook": said["outlook"],
                "scope": said["scope"],
                "gap": found.gap,
                "price": f.price,
                "day_range": f.day_range / f.price,
                "market_price": market and market.price,
            }
        )


def _money(x: float) -> str:
    size = abs(x)
    unit, name = (1e9, "bn") if size >= 1e9 else (1e6, "m")
    return f"${x / unit:,.2f}{name}" if name == "bn" else f"${x / unit:,.0f}{name}"
