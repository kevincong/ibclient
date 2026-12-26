"""The agent's work: study a piece of news and maybe trade it, look after a position. A small model reads
each piece of news first: most of it is routine, and reading it costs a fortieth of what the model that
decides costs.

It decides once, looking at the first account. Any other account gets the same decision, under its own
limits, so running on paper and live side by side costs no extra model calls and differs only in how
the orders go. The model isn't told about the others, nor which kind of account it trades.
"""

import hashlib
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from agents import config
from agents.account import Account, Facts, Holding, Idea, NotNow
from agents.events import Event
from agents.llm import Claude
from agents.loop import Refused, Run, Tool, run_agent
from agents.score import MARKET, SORT_DAYS
from app.core import clock
from app.core.market_calendar import now_ny

PROMPTS = Path(__file__).parent / "prompts"
# Characters of a text the model gets; a cut is said. What matters comes first: in the 36 filings worth reading
# of 2026-12-23, some over 500,000 long, every figure that made them so stood in the first 6,300.
MAX_NEWS = 12_000
MAX_SORT = 20_000  # the first look costs a thirtieth of a study, so it may see more
CONVICTION = {"low": 1 / 3, "medium": 2 / 3, "high": 1.0}


class Forecast(BaseModel):
    direction: Literal["up", "down"] = Field(description="Where the stock goes, next to the market")
    chance: float = Field(
        ge=0.5, le=1, description="Chance that it beats the market in that direction"
    )
    hold_days: int = Field(ge=1, le=10, description="Over how many trading days")
    reason: str = Field(description="In one or two sentences")


class OpenPosition(Forecast):
    not_priced_in: str = Field(description="What the market hasn't taken in yet")
    wrong_if: str = Field(description="What would prove the trade wrong before its last day")
    conviction: Literal["low", "medium", "high"] = Field(
        description="A third, two thirds or all of the risk allowed per trade"
    )
    stop_ranges: float = Field(
        ge=1.5, le=3, description="The stop's distance from the price, in average daily ranges"
    )


class TightenStop(BaseModel):
    stop_price: float = Field(gt=0)
    reason: str


class Reason(BaseModel):
    reason: str


@dataclass
class Desk:
    claude: Claude
    accounts: Sequence[Account]  # the first is the one the model looks at
    log: Callable[[str], None] = print

    async def study(self, event: Event) -> Run:
        """Ask about one piece of news. An order goes out inside the run, if one does. ``NotNow``: the
        model wasn't asked, try again later."""
        try:
            facts = await self.accounts[0].screen(event.symbol)
        except NotNow:
            raise
        except Refused as e:
            return self._unasked(event.symbol, str(e))

        market = await self.accounts[0].facts(MARKET)
        first = await self._sort(event, facts)
        self._note("sort", event, facts, market, first)
        if first.transient or first.reason == "routine":
            return first

        async def open_position(a: OpenPosition) -> Any:
            idea = Idea(
                symbol=event.symbol,  # never the model's choice: the news can't redirect the order
                side=1 if a.direction == "up" else -1,
                conviction=CONVICTION[a.conviction],
                stop_ranges=a.stop_ranges,
                hold_days=a.hold_days,
                facts=facts,
                event=event.id,
                wrong_if=a.wrong_if,
            )
            return await self._each("open", event.symbol, lambda account: account.enter(idea))

        async def pass_event(a: Forecast) -> str:
            return "Noted."

        tools = [
            Tool(
                "open_position",
                # Never the symbol: tools and system prompt are cached, and shared only while they are
                # the same to the letter.
                "Open a position in the stock the news is about: up buys it, down sells it short. There "
                "is one order per piece of news.",
                OpenPosition,
                open_position,
                ends=True,
            ),
            Tool(
                "pass_event",
                "Don't trade this news. Give your forecast anyway.",
                Forecast,
                pass_event,
                ends=True,
            ),
        ]
        prompt = f"{as_news(event)}\n\n{await self._numbers(event.symbol, facts, market)}"
        run = await self._ask("study", event.symbol, prompt, tools, {"event": event.id})
        self._note("study", event, facts, market, run)
        return run

    async def _sort(self, event: Event, f: Facts) -> Run:
        """The small model's look: "routine" ends it here. Where it can't say, the other one decides, so
        no news is lost by it."""

        async def noted(a: Reason) -> str:
            return "Noted."

        tools = [
            Tool("worth_reading", "Pass it on.", Reason, noted, ends=True),
            Tool("routine", "Nothing in it that could move the stock.", Reason, noted, ends=True),
        ]
        way = "up" if f.today >= 0 else "down"
        prompt = (
            f"{as_news(event, MAX_SORT)}\n\nSince the last close {event.symbol} went {way} by {f.moved:.1f} "
            "times its average daily range."
        )
        tags = {"event": event.id}
        return await self._ask("sort", event.symbol, prompt, tools, tags, config.TRIAGE, "low")

    async def review(self, symbol: str, news: Event | None = None) -> Run:
        """Ask what to do with a position, on its own or because of news about it. ``NotNow``: as in
        ``study``. A stock is often halted while news about it comes out, and has no price."""
        lead = self.accounts[0]
        await lead.sync()
        holding, facts = lead.book.positions.get(symbol), await lead.facts(symbol)
        if holding is None or not holding.entry or facts is None:
            raise NotNow(f"There is no position in {symbol} or no current price.")

        async def keep_position(a: Reason) -> str:
            return "Noted."

        async def tighten_stop(a: TightenStop) -> Any:
            return await self._each("tighten", symbol, lambda x: x.tighten(symbol, a.stop_price))

        async def close_position(a: Reason) -> Any:
            return await self._each("close", symbol, lambda account: account.close(symbol))

        tools = [
            Tool("keep_position", "Leave it as it is.", Reason, keep_position, ends=True),
            Tool(
                "tighten_stop",
                "Move the stop closer to the price. It can't be moved back.",
                TightenStop,
                tighten_stop,
                ends=True,
            ),
            Tool("close_position", "Close all of it now.", Reason, close_position, ends=True),
        ]
        numbers = await self._numbers(symbol, facts, await lead.facts(MARKET))
        prompt = f"{_position(holding, facts)}\n\n{numbers}"
        if news is not None:
            prompt = f"{as_news(news)}\n\n{prompt}"
        tags = {"event": holding.event, "news": news and news.id}
        return await self._ask("review", symbol, prompt, tools, tags)

    async def _numbers(self, symbol: str, f: Facts, market: Facts | None) -> str:
        """The forecast is about the stock next to the market, so the market's move is shown too."""
        lines = [
            f"{symbol} now ({now_ny():%A %Y-%m-%d %H:%M} New York time):",
            f"- price {f.price:.2f}, spread {f.spread:.2%} of it",
            f"- today {f.today:+.1%}, the five sessions before {f.week:+.1%}",
            f"- average daily range {f.day_range:.2f}, {f.day_range / f.price:.1%} of the price",
            *(f"- {line}" for line in await self.accounts[0].background(symbol)),
        ]
        if market:
            lines.append(
                f"- the market ({MARKET}): today {market.today:+.1%}, the five sessions before "
                f"{market.week:+.1%}"
            )
        return "\n".join(lines)

    def _note(self, kind: str, event: Event, f: Facts, market: Facts | None, run: Run) -> None:
        """What was said about a stock, and the prices then: ``score`` measures it once it is over."""
        if run.outcome != "decided":
            return
        said = run.tool_calls[-1]["input"]
        row = {"time": clock.time(), "run": run.id, "kind": kind, "event": event.id}
        row |= {
            "symbol": event.symbol,
            "said": run.reason,
            "days": said.get("hold_days", SORT_DAYS),
        }
        if "chance" in said:
            row |= {"side": 1 if said["direction"] == "up" else -1, "chance": said["chance"]}
        row |= {"price": f.price, "day_range": f.day_range / f.price}
        self.claude.journal.forecast(row | {"market_price": market and market.price})

    async def _ask(
        self,
        kind: str,
        symbol: str,
        prompt: str,
        tools: list[Tool],
        tags: dict,
        model: str = config.TRADER,
        effort: str = "medium",
    ) -> Run:
        return await ask(self.claude, self.log, kind, symbol, prompt, tools, tags, model, effort)

    async def _each(
        self, what: str, symbol: str, act: Callable[[Account], Awaitable[dict]]
    ) -> dict:
        """``act`` in the first account; its answer is the model's. Where it refuses, nothing goes to
        the others. What the others answer is journaled and never shown."""
        lead, *others = self.accounts
        answer = await self._journaled(what, symbol, lead, act)
        for account in others:
            try:
                await self._journaled(what, symbol, account, act)
            except Refused:
                continue  # its own limits; journaled
            except Exception as e:
                self.log(f"[{symbol}] {what} error in {account.name}: {type(e).__name__}: {e}")
        return answer

    async def _journaled(
        self, what: str, symbol: str, account: Account, act: Callable[[Account], Awaitable[dict]]
    ) -> dict:
        row = {"time": clock.time(), "account": account.name, "what": what, "symbol": symbol}
        try:
            answer = await act(account)
        except Exception as e:
            refused = isinstance(e, Refused)
            row |= {"ok": False, "why": str(e) if refused else f"{type(e).__name__}: {e}"}
            raise
        else:
            row |= {"ok": True, **answer}
            return answer
        finally:
            self.claude.journal.order(row)

    def _unasked(self, symbol: str, why: str) -> Run:
        run = Run("")
        run.end("no decision", f"the model wasn't asked: {why}")
        self.log(f"[{symbol}] {run.reason}")
        return run


async def ask(
    claude: Claude,
    log: Callable[[str], None],
    kind: str,
    symbol: str,
    prompt: str,
    tools: list[Tool],
    tags: dict,
    model: str = config.TRADER,
    effort: str = "medium",
) -> Run:
    """One question to the model, with the instructions of ``prompts/<kind>.md``."""
    system = (PROMPTS / f"{kind}.md").read_text()
    version = hashlib.sha256(system.encode()).hexdigest()[:12]
    run = await run_agent(
        claude,
        model=model,
        effort=effort,
        system=system,
        prompt=prompt,
        tools=tools,
        tags={"kind": kind, "symbol": symbol, "prompt": version, **tags},
    )
    log(_told(kind, symbol, run))
    return run


DONE = {
    "worth_reading": "worth reading",
    "routine": "routine",
    "open_position": "opened",
    "pass_event": "passed",
    "keep_position": "kept as it is",
    "tighten_stop": "stop moved closer",
    "close_position": "closed",
    "take_side": "takes a side",
    "stay_out": "stays out",
}


def _told(kind: str, symbol: str, run: Run) -> str:
    """A run as one line of the log. A decision starts with "[SYM] sort: ", "[SYM] study: " or "[SYM]
    review: ": the dashboard and the alerts then take it for information, whatever words the model's
    reason holds."""
    if run.outcome != "decided":
        return f"[{symbol}] {kind} {run.outcome}: {run.reason}"
    said = run.tool_calls[-1]["input"]
    view = f", {said['direction']} {said['chance']:.0%}" if "chance" in said else ""
    view += f" over {said['hold_days']} days" if "hold_days" in said else ""
    return f"[{symbol}] {kind}: {DONE[run.reason]}{view}. {' '.join(said['reason'].split())}"


# --- what the model reads ---


def as_news(event: Event, most: int = MAX_NEWS) -> str:
    """The news as one JSON value: whatever its text contains, it can't end early and go on as ours."""
    text, note = event.text, ""
    if len(text) > most:
        note = f" (the first {most} of its {len(text)} characters)"
        text = text[:most]
    content = json.dumps({"title": event.title, "text": text}, ensure_ascii=False)
    when = f"{event.time:%A %Y-%m-%d %H:%M}"
    return f"News about {event.symbol} from {event.source}, out since {when} New York time{note}:\n{content}"


def _position(h: Holding, f: Facts) -> str:
    gain = h.side * (f.price / h.entry - 1)
    return (
        f"Your position: {'long' if h.side > 0 else 'short'} {h.symbol} since {h.opened[:10]} at "
        f"{h.entry:.2f}, now {gain:+.1%}.\n"
        f"- stop at {h.stop:.2f}\n"
        f"- last day {h.close_by}\n"
        f"- it would be wrong if: {h.wrong_if}"
    )
