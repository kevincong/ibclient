"""Reading results releases: a company reported since yesterday's close and its stock opened far from there.
Which way does it go until today's close? The answers are written down and scored (``score.py``); nothing
here can place an order.

Why these: over 2023 to 2025 neither the gap nor the first two hours told which way such a stock went on,
while it moved several percent. If the text tells it, it has to show here.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from agents.account import EXCHANGES, STOCK_TYPES, Facts, background, facts, iso_day
from agents.desk import as_news, ask
from agents.events import Event
from agents.llm import Claude
from agents.loop import Run, Tool
from agents.score import MARKET
from agents.score import RELEASE as KIND  # its runs and forecasts in the journal
from app.core import clock
from app.core.market_calendar import now_ny
from utils import BackendClient

MAX_TEXT = 16_000  # characters of a release: the outlook often follows the first tables
MIN_GAP = 1.5  # the open against the close before, in average daily ranges
# A stock one could trade: its price, and the dollars that change hands a day.
MIN_PRICE = 5.0
MIN_DOLLARS = 20e6


class Call(BaseModel):
    direction: Literal["up", "down"] = Field(
        description="Where the stock goes from now to today's close, next to the market"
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
    gap: float  # the open against the close before
    since_open: float

    @property
    def size(self) -> float:
        """The gap in average daily ranges, up or down."""
        f = self.facts
        return abs(self.gap) * (f.price / (1 + f.today)) / f.day_range


async def jump(backend: BackendClient, symbol: str) -> Jump | str:
    """The stock's numbers, or why it isn't read."""
    info = await backend.contract_info(symbol, unknown={}) or {}
    if info.get("stockType") not in STOCK_TYPES or info.get("primaryExchange") not in EXCHANGES:
        return "not a listed company stock"
    if (now := await facts(backend, symbol)) is None:
        return "no current price"
    if now.price < MIN_PRICE:
        return f"costs less than ${MIN_PRICE:g}"
    bars = await backend.history(symbol, "1 day", "2 M", use_rth=True)
    today = now_ny().date().isoformat()
    past = [b for b in bars if iso_day(b["date"]) < today][-20:]
    first = next((b for b in bars if iso_day(b["date"]) == today), None)
    if first is None or not first.get("open") or not past:
        return "no opening price"
    if sum(b["close"] * (b.get("volume") or 0) for b in past) / len(past) < MIN_DOLLARS:
        return f"less than ${MIN_DOLLARS / 1e6:g}M traded a day"
    found = Jump(now, first["open"] / past[-1]["close"] - 1, now.price / first["open"] - 1)
    return found if found.size >= MIN_GAP else f"gap of {found.size:.1f} daily ranges only"


@dataclass
class Reader:
    claude: Claude
    backend: BackendClient
    log: Callable[[str], None] = print

    async def read(self, event: Event, found: Jump) -> Run:
        """Ask about one release and write the answer down with the prices of this moment."""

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
            self._note(event, found, market, run)
        return run

    async def _numbers(self, symbol: str, found: Jump, market: Facts | None) -> str:
        f = found.facts
        lines = [
            f"{symbol} now ({now_ny():%A %Y-%m-%d %H:%M} New York time):",
            f"- opened {found.gap:+.1%} from yesterday's close, {found.size:.1f} times its average daily range",
            f"- price {f.price:.2f}, {found.since_open:+.1%} since the open",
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

    def _note(self, event: Event, found: Jump, market: Facts | None, run: Run) -> None:
        said, f = run.tool_calls[-1]["input"], found.facts
        self.claude.journal.forecast(
            {
                "time": clock.time(),
                "run": run.id,
                "kind": KIND,
                "event": event.id,
                "symbol": event.symbol,
                "said": run.reason,
                "days": 0,  # until today's close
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
