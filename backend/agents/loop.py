"""One agent run: the model thinks, calls tools, reads their answers, until it calls a tool that ends
the run. Whatever goes wrong ends it without a decision, and without a decision nothing is traded.

The conversation only ever grows. The API checks that what came before a reply hasn't changed since,
so nothing sent is edited, shortened or dropped.
"""

import asyncio
import json
import traceback
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from anthropic import transform_schema
from pydantic import BaseModel, ValidationError

from agents.config import DEFAULT_LIMITS, Limits
from agents.llm import USABLE, Claude, ModelFailed
from app.core import clock


class Refused(Exception):
    """A tool says no. The model reads the reason and may try something else."""


@dataclass(frozen=True)
class Tool:
    """A function the model may call. Its input is checked against ``args`` before ``run`` sees it:
    the API enforces the types, not limits such as a number's range."""

    name: str
    description: str
    args: type[BaseModel]
    run: Callable[[Any], Awaitable[Any]]
    ends: bool = False  # a success ends the run

    def spec(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "strict": True,
            "input_schema": transform_schema(self.args),
        }


@dataclass
class Run:
    """``outcome``: "decided" (``result`` is what the ending tool returned), "no decision" (a limit, or
    the model stopped without calling an ending tool) or "failed" (``reason``)."""

    id: str
    outcome: str = "failed"
    reason: str = "cancelled"
    result: Any = None
    transient: bool = False  # a failure worth another try later
    turns: int = 0
    seconds: float = 0.0
    tool_calls: list[dict] = field(default_factory=list)
    messages: list[dict] = field(default_factory=list)
    trace: str = ""  # of an unexpected error

    def end(self, outcome: str, reason: str) -> None:
        self.outcome, self.reason = outcome, reason


async def run_agent(
    claude: Claude,
    *,
    model: str,
    system: str,
    prompt: str,
    tools: Sequence[Tool],
    effort: str = "medium",
    limits: Limits = DEFAULT_LIMITS,
    tags: dict | None = None,
) -> Run:
    """Run one agent to its decision. ``tags`` (event id, prompt version ...) go to the journal."""
    run, started = Run(uuid.uuid4().hex[:12]), clock.monotonic()
    request = {
        "model": model,
        "max_tokens": limits.output_tokens,
        # Tools and system prompt are cached: all runs of a kind share them.
        "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        "output_config": {"effort": effort},
        "tools": [t.spec() for t in tools],
    }
    run.messages.append({"role": "user", "content": prompt})
    try:
        await _converse(run, claude, request, tools, limits, started + limits.seconds)
    except ModelFailed as e:
        run.end("failed", str(e))
        run.transient = e.transient
    except Exception as e:  # a bug, maybe halfway through an order: stop, never carry on guessing
        run.end("failed", f"{type(e).__name__}: {e}")
        run.trace = traceback.format_exc()
    finally:  # a cancelled run is journaled too
        run.seconds = round(clock.monotonic() - started, 2)
        head = {"time": clock.time(), "model": model, "effort": effort, "system": system}
        claude.journal.run({**(tags or {}), **head, **asdict(run)})
    return run


async def _converse(
    run: Run, claude: Claude, request: dict, tools: Sequence[Tool], limits: Limits, deadline: float
) -> None:
    ending = " or ".join(t.name for t in tools if t.ends)
    reminded = retried = False
    while run.turns < limits.turns:
        left = deadline - clock.monotonic()
        if left <= 0:
            return run.end("no decision", f"{limits.seconds:g} s used")
        run.turns += 1
        try:  # only the model is timed out: a tool may be halfway through an order
            async with asyncio.timeout(left):
                # The conversation is cached from the second call on: keeping it costs a quarter more,
                # and almost every run is over after one call.
                said = list(run.messages)
                cached = {"cache_control": {"type": "ephemeral"}} if len(said) > 1 else {}
                reply = await claude.create(run.id, **request, **cached, messages=said)
        except TimeoutError:
            return run.end("no decision", f"{limits.seconds:g} s used")
        stop, content = reply["stop_reason"], reply["content"]
        if stop == "schema_enforcement_failed" and not retried:
            retried = True  # nothing in it is usable: ask the same again, once
            continue
        if stop not in USABLE:  # a refusal, max_tokens ...: its tool calls may be cut short
            raise ModelFailed(f"the reply ended with {stop}")
        run.messages.append({"role": "assistant", "content": content})
        uses = [block for block in content if block["type"] == "tool_use"]
        if not uses:
            if reminded:
                return run.end("no decision", f"it stopped without calling {ending}")
            reminded = True
            run.messages.append({"role": "user", "content": f"Finish by calling {ending}."})
            continue
        answers: list[dict] = []
        run.messages.append({"role": "user", "content": answers})
        for use in uses:
            tool = next((t for t in tools if t.name == use["name"]), None)
            ok, output = await _call(tool, use)
            run.tool_calls.append(
                {"name": use["name"], "input": use["input"], "ok": ok, "output": output}
            )
            answers.append(
                {
                    "type": "tool_result",
                    "tool_use_id": use["id"],
                    "content": output
                    if isinstance(output, str)
                    else json.dumps(output, default=str),
                    **({} if ok else {"is_error": True}),
                }
            )
            if ok and tool is not None and tool.ends:  # calls after the decision don't run
                run.result = output
                return run.end("decided", tool.name)
    run.end("no decision", f"{limits.turns} turns used")


async def _call(tool: Tool | None, use: dict) -> tuple[bool, Any]:
    """(it worked, what the model reads)."""
    if tool is None:
        return False, f"There is no tool {use['name']}."
    try:
        args = tool.args.model_validate(use["input"])
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(map(str, p['loc']))}: {p['msg']}" for p in e.errors())
        return False, f"Invalid input. {problems}"
    try:
        return True, await tool.run(args)
    except Refused as e:
        return False, str(e)
