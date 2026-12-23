#!/usr/bin/env python3
"""Smoke test of the trading agents (backend/agents) against the real things: this machine's setup,
the running backend, and on request the Claude API and paper TWS.

Usage: scripts/agent_smoke.py [--backend URL] [--claude] [--orders SYMBOL]

Always, free and read-only: the SDK, Claude access (asks the API for the two models, no tokens), what
was spent today against the cap, whether the backend is on an account agents have limits for, and
whether filings can be read from the SEC (a handful of requests with ``SEC_USER_AGENT``).

``--claude``: one real run of the loop with the small model: read a number with a tool, answer with
another. Costs well under a cent, counts toward the daily cap and is journaled.

``--orders SYMBOL`` (PAPER ONLY, regular hours, places real paper orders, tagged ``algo:agent_smoke``):
the whole workflow on a real market with scripted answers in place of the model's, so it costs nothing
in model calls: made-up news, an entry of a few shares with its stop, the stop moved closer, a stop
cancelled behind the agent's back and put back by its guard, the close. It refuses unless /health is
a paper account with live data, and SYMBOL is $5-100, not held and no algo's. It ends flat with no
order left, whatever failed, and its fills are left out of the scorecard. Announce it first: the orders
show in TWS.

Exit status 1 on any FAIL. An access that isn't set up is a SKIP. The output is masked.
"""

import argparse
import asyncio
import os
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend" / "algo"), str(ROOT / "scripts")]

import anthropic  # noqa: E402
import httpx  # noqa: E402
from backtest.redact import mask  # noqa: E402
from fee_probe import EXCLUDED, add_exclusions, algo_symbols, check_health  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from agents import config  # noqa: E402
from agents.account import Account, Book  # noqa: E402
from agents.desk import Desk  # noqa: E402
from agents.events import Event  # noqa: E402
from agents.inbox import fresh_since  # noqa: E402
from agents.journal import Journal  # noqa: E402
from agents.llm import Claude  # noqa: E402
from agents.loop import Tool, run_agent  # noqa: E402
from agents.sec import Edgar  # noqa: E402
from app.core.market_calendar import now_ny  # noqa: E402
from utils import BackendClient, OwnershipLedger  # noqa: E402

OWNER = "agent_smoke"
RISK_USD = 10.0  # a few shares


class Report:
    def __init__(self) -> None:
        self.failed = 0

    def __call__(self, ok: bool | None, what: str, detail: object = "") -> bool:
        """``ok`` None: skipped."""
        word = "SKIP" if ok is None else "PASS" if ok else "FAIL"
        self.failed += ok is False
        print(mask(f"{word}  {what}{f': {detail}' if detail != '' else ''}"))
        return bool(ok)


# --- always ---


async def setup(report: Report, client: BackendClient, journal: Journal) -> bool:
    """The free checks. Returns whether Claude can be called."""
    report(True, "Anthropic SDK", anthropic.__version__)
    access = True
    for model in (config.TRADER, config.TRIAGE):
        try:
            found = await anthropic.AsyncAnthropic(timeout=30, max_retries=1).models.retrieve(model)
            report(found.id == model, f"model {model}", "available")
        except (TypeError, anthropic.AuthenticationError) as e:  # TypeError: nobody signed in
            access = report(None, f"model {model}", f"no Claude API access ({type(e).__name__})")
        except anthropic.AnthropicError as e:
            access = report(False, f"model {model}", f"{type(e).__name__}: {e}")
    spent, cap = journal.spent_today(), config.DAILY_CAP_USD
    report(spent < cap, "model spending today", f"${spent:.2f} of ${cap:.2f}")
    health = await client.get("/health") or {}
    report(bool(health.get("ib_connected")), "backend connected to TWS")
    limits = config.TRADE_LIMITS.get(health.get("mode") or "")
    report(
        limits is not None,
        f"agents have limits for this account ({health.get('mode')})",
        limits or "none",
    )
    await news(report)
    return access


async def news(report: Report) -> None:
    if not (contact := os.environ.get("SEC_USER_AGENT")):
        report(None, "news from the SEC", "SEC_USER_AGENT isn't set")
        return
    edgar, since = Edgar(contact), fresh_since(now_ny())
    try:
        filings = await edgar.filings(since)
        last = await edgar.read(filings[-1]) if filings else None
    except httpx.HTTPError as e:
        report(False, "news from the SEC", f"{type(e).__name__}: {e}")
    else:
        text = f", the last {last.symbol} with {len(last.text):,} characters" if last else ""
        ok = last is None or len(last.text) > 100
        report(ok, "news from the SEC", f"{len(filings)} filings since {since:%a %H:%M}{text}")
    finally:
        await edgar.aclose()


# --- --claude ---


class Look(BaseModel):
    symbol: str


class Answer(BaseModel):
    price: float


async def claude_run(report: Report, journal: Journal) -> None:
    async def price(args: Look) -> dict:
        return {"symbol": args.symbol, "price": 41.75}

    async def answer(args: Answer) -> float:
        return args.price

    before = journal.spent_today()
    run = await run_agent(
        Claude(journal),
        model=config.TRIAGE,
        system="Look up the price you are asked for with `price`, then give it with `answer`.",
        prompt="What does XYZ cost?",
        tools=[
            Tool("price", "The current price of a stock.", Look, price),
            Tool("answer", "Give the answer.", Answer, answer, ends=True),
        ],
        effort="low",
        tags={"kind": "smoke"},
    )
    used = [c["name"] for c in run.tool_calls]
    ok = run.outcome == "decided" and run.result == 41.75 and used == ["price", "answer"]
    cost = journal.spent_today() - before
    report(
        ok,
        "a real run",
        f"{run.outcome}, {run.reason}; tools {used}, {run.seconds:g} s, ${cost:.5f}",
    )


# --- --orders ---


class Script:
    """Answers in place of the model's: ``(tool, input)`` each. ``input`` may be a function, called when
    the answer is needed: a stop depends on the entry before it."""

    def __init__(self, *answers: tuple[str, dict | Callable[[], dict]]) -> None:
        self.answers = list(answers)
        self.messages = self

    async def create(self, **request: Any) -> anthropic.types.Message:
        name, given = self.answers.pop(0)
        use = {"type": "tool_use", "id": f"toolu_{len(self.answers)}", "name": name}
        return anthropic.types.Message.model_validate(
            {
                "id": "msg_scripted",
                "type": "message",
                "role": "assistant",
                "model": request["model"],
                "content": [use | {"input": given() if callable(given) else given}],
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
        )


async def refusal(client: BackendClient, symbol: str) -> list[str]:
    """Why no order may be sent (empty: go)."""
    bad = check_health(await client.get("/health") or {})
    algos = (await client.get("/algos/") or {}).get("data") or []
    if symbol in algo_symbols(algos):
        bad.append(f"{symbol} is an algo's")
    if ((await client.positions_or_none() or {}).get(symbol) or {}).get("position"):
        bad.append(f"{symbol} is held")
    quote = await client.quote(symbol) or {}
    if not quote.get("live") or not 5 <= (quote.get("bid") or 0) <= 100:
        bad.append(f"{symbol} has no live price between $5 and $100")
    return bad


async def orders(report: Report, client: BackendClient, symbol: str, folder: Path) -> None:
    bad = await refusal(client, symbol)
    if not report(not bad, "paper orders allowed now", "; ".join(bad) or symbol):
        return
    base = config.TRADE_LIMITS["paper_trading"]
    limits = config.TradeLimits(
        risk_usd=RISK_USD,
        position_usd=500,
        positions=1,
        entries_per_day=1,
        day_loss_usd=base.day_loss_usd,
    )
    account = Account("smoke", client, "paper_trading", limits, Book(folder / "book.json"))
    entry = {
        "direction": "up", "chance": 0.5, "hold_days": 1, "reason": "smoke test", "not_priced_in": "-",
        "wrong_if": "-", "conviction": "high", "stop_ranges": 3.0,
    }  # fmt: skip

    def closer() -> dict:
        h = account.book.positions[symbol]
        return {"stop_price": round(h.stop + (h.entry - h.stop) / 4, 2), "reason": "smoke test"}

    script = Script(
        ("worth_reading", {"reason": "-"}),
        ("open_position", entry),
        ("tighten_stop", closer),
        ("close_position", {"reason": "-"}),
    )
    desk = Desk(Claude(Journal(folder / "journal"), client=script), [account])
    now = now_ny()
    news = Event(f"smoke-{now:%H%M%S}", symbol, now, "smoke test", "Made-up news", "Not real.")

    async def working() -> list[tuple]:
        rows = await client.open_orders_answered()
        return [
            (o["orderType"], o["action"], o.get("tif"), o["orderId"])
            for o in rows
            if o["symbol"] == symbol
        ]

    try:
        run = await desk.study(news)
        stops = await working()
        opened = run.reason == "open_position" and [s[:3] for s in stops] == [
            ("STP", "SELL", "GTC")
        ]
        if not report(
            opened,
            "entry with its stop",
            f"{run.outcome}, {run.reason}, {run.result}, orders {stops}",
        ):
            return
        run = await desk.review(symbol)
        after = await working()
        moved = run.reason == "tighten_stop" and len(after) == 1 and after[0][3] != stops[0][3]
        if not report(
            moved, "stop moved closer, never two", f"{run.reason}, {run.result}, orders {after}"
        ):
            return
        await client.cancel_confirmed(after[0][3], symbol)
        await account.guard()
        back = await working()
        restored = [s[:3] for s in back] == [("STP", "SELL", "GTC")]
        if not report(restored, "the guard put a lost stop back", back):
            return
        run = await desk.review(symbol)
        closed = run.reason == "close_position"
        report(closed, "closed", f"{run.outcome}, {run.reason}, {run.result}")
    finally:
        await flat(report, client, symbol)
        fills = [f for f in await client.executions() or [] if f.get("orderRef") == f"algo:{OWNER}"]
        add_exclusions(EXCLUDED, fills, f"{now:%Y-%m-%d}", "agent smoke test")


async def flat(report: Report, client: BackendClient, symbol: str) -> None:
    """Close what is left and cancel this test's orders, then look."""

    async def left() -> tuple[float, list]:
        held = ((await client.positions_or_none() or {}).get(symbol) or {}).get("position") or 0
        return held, [o for o in await client.open_orders_answered() if o["symbol"] == symbol]

    held, rows = await left()
    if held:
        await client.close_symbol(symbol)
    for o in rows if not held else (await left())[1]:
        await client.cancel(o["orderId"])
    for _ in range(10):
        await asyncio.sleep(1)
        held, rows = await left()
        if not held and not rows:
            break
    report(
        not held and not rows, "left flat, no order working", f"{held:g} shares, {len(rows)} orders"
    )


async def main() -> int:
    ap = argparse.ArgumentParser(description="Smoke test of the trading agents")
    ap.add_argument("--backend", default=os.environ.get("BACKEND_URL", "http://localhost:8000"))
    ap.add_argument("--claude", action="store_true", help="one real, paid run (under a cent)")
    ap.add_argument(
        "--orders", metavar="SYMBOL", help="PAPER ONLY: the whole workflow with real orders"
    )
    args = ap.parse_args()
    report, journal = Report(), Journal()
    with tempfile.TemporaryDirectory() as folder:
        client = BackendClient(
            lambda line: print(mask(f"      {line}")), base_url=args.backend, owner=OWNER
        )
        client.ledger = OwnershipLedger(OWNER, log_dir=folder)  # not among the algos' own files
        try:
            access = await setup(report, client, journal)
            if args.claude and access:
                await claude_run(report, journal)
            elif args.claude:
                report(None, "a real run", "needs Claude API access")
            if args.orders:
                await orders(report, client, args.orders.upper(), Path(folder))
        finally:
            await client.aclose()
    print(f"{datetime.now():%H:%M:%S} {'FAILED' if report.failed else 'OK'}")
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
