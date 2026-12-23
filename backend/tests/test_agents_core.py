"""The agent core (backend/agents): the run loop, what a call costs and the daily cap, saved replies,
simulated time. The API is a script of replies behind the real SDK: no network, no key, no cost."""

import asyncio
import json
import os
import subprocess
import sys
import time

import anthropic
import httpx2
import pytest
from backtest import vclock
from pydantic import BaseModel, Field

from agents import config
from agents.config import Limits
from agents.journal import Journal
from agents.llm import Claude, cost_usd
from agents.loop import Refused, Tool, run_agent
from app.core import clock
from conftest import BACKEND_DIR

USAGE = {"input_tokens": 1000, "output_tokens": 500}


def reply(*content, stop=None, usage=USAGE):
    """A Messages API answer: strings are text blocks, (name, input) tuples tool calls."""
    blocks = [{"type": "thinking", "thinking": "", "signature": "sig"}]
    for n, c in enumerate(content):
        if isinstance(c, str):
            blocks.append({"type": "text", "text": c})
        else:
            blocks.append({"type": "tool_use", "id": f"tu_{n}", "name": c[0], "input": c[1]})
    calls = any(b["type"] == "tool_use" for b in blocks)
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": config.TRADER,
        "content": blocks,
        "stop_reason": stop or ("tool_use" if calls else "end_turn"),
        "stop_sequence": None,
        "usage": usage,
    }


def worth(reason="It raises its outlook."):
    return reply(("worth_reading", {"reason": reason}))


def routine(reason="A buyback that is already running."):
    return reply(("routine", {"reason": reason}))


class Api:
    """The API behind the real SDK client: answers from ``script`` in order, keeps the requests. An
    int in the script is an HTTP error, a number of seconds after ``"wait"`` a slow answer. With
    ``sorts`` the small model answers by itself, from that list and then "worth reading"; what it was
    asked is in ``sorted``."""

    def __init__(self, *script, simulated=False, sorts=None):
        self.script, self.requests, self.headers = list(script), [], []
        self.sorts, self.sorted = sorts, []
        if simulated:
            transport = httpx2.MockTransport(self.answer)
            http = anthropic.DefaultHttpxClient(transport=transport)
            self.client = anthropic.Anthropic(api_key="secret-key", max_retries=0, http_client=http)
        else:
            transport = httpx2.MockTransport(self.answer_async)
            http = anthropic.DefaultAsyncHttpxClient(transport=transport)
            self.client = anthropic.AsyncAnthropic(
                api_key="secret-key", max_retries=0, http_client=http
            )

    def answer(self, request):
        body = json.loads(request.content)
        if self.sorts is not None and body["model"] == config.TRIAGE:
            self.sorted.append(body)
            item = self.sorts.pop(0) if self.sorts else worth()
        else:
            self.requests.append(body)
            self.headers.append(request.headers)
            assert self.script, "more model calls than the script has answers for"
            item = self.script.pop(0)
        if isinstance(item, int):
            body = {"type": "error", "error": {"type": "api_error", "message": "because"}}
            return httpx2.Response(item, json=body)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, httpx2.Response):
            return item
        return httpx2.Response(200, json=item)

    async def answer_async(self, request):
        if self.script and isinstance(self.script[0], tuple):
            await asyncio.sleep(self.script.pop(0)[1])
        return self.answer(request)


class Look(BaseModel):
    symbol: str


class Decide(BaseModel):
    side: str
    chance: float = Field(ge=0, le=1)


class Desk:
    """Two tools: ``look`` reads (``answers``: what it returns or raises), ``decide`` ends the run."""

    def __init__(self, **answers):
        self.answers, self.done = answers, []

    async def look(self, args):
        self.done.append(("look", args.symbol))
        answer = self.answers.get(args.symbol, {"price": 10.0})
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def decide(self, args):
        self.done.append(("decide", args.side))
        if args.side in self.answers:
            raise self.answers[args.side]
        return {"traded": args.side}

    def tools(self):
        return [
            Tool("look", "Read a price.", Look, self.look),
            Tool("decide", "Decide.", Decide, self.decide, ends=True),
        ]


LONG = ("decide", {"side": "long", "chance": 0.6})


def run(api, tmp_path, desk=None, limits=None, cap=5.0, **kw):
    claude = Claude(Journal(tmp_path), cap_usd=cap, client=api.client, **kw)
    return asyncio.run(
        run_agent(
            claude,
            model=config.TRADER,
            system="You trade.",
            prompt="News.",
            tools=(desk or Desk()).tools(),
            limits=limits or Limits(),
            tags={"event": "e1"},
        )
    )


def journal(tmp_path, name):
    j = Journal(tmp_path)
    return j.read(name, j._today())


# --- the loop ---


def test_a_run_reads_then_decides(tmp_path):
    api, desk = Api(reply("Let me look.", ("look", {"symbol": "T"})), reply(LONG)), Desk()
    r = run(api, tmp_path, desk)
    assert (r.outcome, r.reason, r.result) == ("decided", "decide", {"traded": "long"})
    assert desk.done == [("look", "T"), ("decide", "long")] and r.turns == 2
    answer = api.requests[1]["messages"][-1]
    assert answer["role"] == "user"
    assert answer["content"] == [
        {"type": "tool_result", "tool_use_id": "tu_1", "content": '{"price": 10.0}'}
    ]


def test_the_conversation_only_grows(tmp_path):
    """The API refuses a request whose earlier part changed since the model's last reply."""
    api = Api(
        reply(("look", {"symbol": "A"}), ("look", {"symbol": "B"})),
        reply("Hmm."),
        reply(("look", {"symbol": "C"})),
        reply(LONG),
    )
    assert run(api, tmp_path).outcome == "decided"
    for before, after in zip(api.requests, api.requests[1:], strict=False):
        n = len(before["messages"])
        assert after["messages"][:n] == before["messages"] and len(after["messages"]) > n
        fixed = ("model", "system", "tools", "max_tokens", "output_config")
        assert all(after[k] == before[k] for k in fixed)
    # Keeping the conversation for a next call costs a quarter more, and most runs have no next call.
    assert ["cache_control" in r for r in api.requests] == [False, True, True, True]
    echoed = api.requests[1]["messages"][1]
    assert echoed["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig"}


def test_what_a_request_carries(tmp_path):
    api = Api(reply(LONG))
    run(api, tmp_path, limits=Limits(output_tokens=999))
    r = api.requests[0]
    assert r["model"] == "claude-opus-5-6" and r["max_tokens"] == 999
    assert r["output_config"] == {"effort": "medium"}
    assert r["system"][0]["cache_control"] == {"type": "ephemeral"}  # shared with the next run
    # A 400 on this model: sampling settings, forced tool use, thinking switched off.
    assert not {"temperature", "top_p", "top_k", "tool_choice", "thinking"} & set(r)
    assert [t["name"] for t in r["tools"]] == ["look", "decide"]  # what the caller passed, no more
    decide = r["tools"][1]
    assert decide["strict"] is True and decide["input_schema"]["additionalProperties"] is False
    assert decide["input_schema"]["required"] == ["side", "chance"]
    assert "maximum" not in decide["input_schema"]["properties"]["chance"]  # refused in strict mode


def test_several_calls_are_answered_together_in_order(tmp_path):
    api = Api(reply(("look", {"symbol": "A"}), ("look", {"symbol": "B"})), reply(LONG))
    run(api, tmp_path, Desk(A="first", B="second"))
    results = api.requests[1]["messages"][-1]["content"]
    assert [(b["tool_use_id"], b["content"]) for b in results] == [
        ("tu_0", "first"),
        ("tu_1", "second"),
    ]


@pytest.mark.parametrize(
    "call, says",
    [
        (("look", {"symbol": "HALTED"}), "trading is halted"),
        (("sell_everything", {}), "There is no tool sell_everything."),
        (
            ("decide", {"side": "long", "chance": 7}),
            "chance: Input should be less than or equal to 1",
        ),
        (("decide", {"side": "long"}), "chance: Field required"),
    ],
)
def test_a_refused_call_is_told_to_the_model_and_the_run_goes_on(tmp_path, call, says):
    api, desk = Api(reply(call), reply(LONG)), Desk(HALTED=Refused("trading is halted"))
    r = run(api, tmp_path, desk)
    result = api.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True and says in result["content"]
    assert r.outcome == "decided" and [c["ok"] for c in r.tool_calls] == [False, True]


def test_calls_after_the_decision_do_not_run(tmp_path):
    desk = Desk()
    r = run(Api(reply(LONG, ("decide", {"side": "short", "chance": 0.9}))), tmp_path, desk)
    assert r.result == {"traded": "long"} and desk.done == [("decide", "long")]


def test_an_unexpected_error_in_a_tool_ends_the_run(tmp_path):
    """An order may be half done: the model must not be told to try again."""
    desk = Desk(long=RuntimeError("socket closed"))
    r = run(Api(reply(LONG)), tmp_path, desk)
    assert (r.outcome, r.reason) == ("failed", "RuntimeError: socket closed")
    assert "in decide" in r.trace and desk.done == [("decide", "long")]


@pytest.mark.parametrize(
    "stop", ["refusal", "max_tokens", "model_context_window_exceeded", "pause_turn"]
)
def test_calls_in_an_incomplete_reply_never_run(tmp_path, stop):
    desk = Desk()
    r = run(Api(reply(LONG, stop=stop)), tmp_path, desk)
    assert (r.outcome, r.reason) == ("failed", f"the reply ended with {stop}")
    assert desk.done == []


def test_a_reply_off_the_schema_is_asked_again_once(tmp_path):
    bad = reply(LONG, stop="schema_enforcement_failed")
    api = Api(bad, reply(LONG))
    assert run(api, tmp_path).outcome == "decided" and api.requests[0] == api.requests[1]
    desk = Desk()
    r = run(Api(bad, bad), tmp_path, desk)
    assert r.reason == "the reply ended with schema_enforcement_failed" and desk.done == []


def test_a_model_that_only_talks_is_reminded_once(tmp_path):
    api = Api(reply("I would buy."), reply("Really."))
    r = run(api, tmp_path)
    assert (r.outcome, r.reason) == ("no decision", "it stopped without calling decide")
    assert api.requests[1]["messages"][-1] == {
        "role": "user",
        "content": "Finish by calling decide.",
    }
    # A call the API dropped for not matching its schema leaves a reply without any. Answering it
    # with an empty message is an error.
    api = Api(reply("Now.", stop="tool_use"), reply(LONG))
    assert run(api, tmp_path).outcome == "decided"
    assert api.requests[1]["messages"][-1]["content"] == "Finish by calling decide."


def test_the_turn_limit_ends_a_run_without_a_decision(tmp_path):
    api = Api(*[reply(("look", {"symbol": "A"}))] * 3)
    r = run(api, tmp_path, limits=Limits(turns=3))
    assert (r.outcome, r.reason, r.turns) == ("no decision", "3 turns used", 3)


def test_the_time_limit_cuts_off_a_slow_model_but_never_a_tool(tmp_path):
    r = run(Api(("wait", 5.0), reply(LONG)), tmp_path, limits=Limits(seconds=0.1))
    assert (r.outcome, r.reason) == ("no decision", "0.1 s used") and r.seconds < 2

    class Slow(Desk):
        async def look(self, args):
            await asyncio.sleep(0.3)
            return await super().look(args)

    desk = Slow()
    r = run(Api(reply(("look", {"symbol": "A"}))), tmp_path, desk, limits=Limits(seconds=0.1))
    assert (r.outcome, r.reason) == ("no decision", "0.1 s used")
    assert desk.done == [("look", "A")]  # it finished, though the time was up


def test_a_cancelled_run_is_journaled(tmp_path):
    async def main():
        api = Api(("wait", 5.0), reply(LONG))
        claude = Claude(Journal(tmp_path), client=api.client)
        task = asyncio.create_task(
            run_agent(claude, model=config.TRADER, system="s", prompt="p", tools=Desk().tools())
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    (row,) = journal(tmp_path, "runs.jsonl")
    assert (row["outcome"], row["reason"]) == ("failed", "cancelled")


# --- API failures ---

NO_CREDITS = {
    "type": "error",
    "error": {"type": "invalid_request_error", "message": "Your credit balance is too low."},
}


@pytest.mark.parametrize(
    "failure, says, transient",
    [
        (429, "429", True),
        (500, "500", True),
        (529, "529", True),
        (400, "400", False),
        (401, "401", True),  # signed out: the same question works after signing in again
        (httpx2.Response(400, json=NO_CREDITS), "credit balance is too low", True),
        (anthropic.CredentialsError("invalid_grant"), "invalid_grant", True),
        (httpx2.ConnectError("no route"), "unreachable: APIConnectionError", True),
        (httpx2.ReadTimeout("slow"), "unreachable: APITimeoutError", True),
    ],
)
def test_an_api_failure_is_no_decision(tmp_path, failure, says, transient):
    desk = Desk()
    r = run(Api(failure), tmp_path, desk)
    assert r.outcome == "failed" and says in r.reason and r.transient is transient
    assert desk.done == [] and journal(tmp_path, "calls.jsonl") == []


def test_no_sign_in_is_said_plainly(tmp_path, monkeypatch):
    """The SDK reports it as a TypeError, which reads like a bug."""
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # no signed-in profile either

    class NoClient:
        client = None

    r = run(NoClient, tmp_path)
    assert r.reason == "no Claude API access: sign in or set ANTHROPIC_API_KEY" and r.transient


# --- money ---


def test_cost_from_the_reply_s_token_counts():
    million = 1_000_000
    opus = "claude-opus-5-6"
    assert cost_usd(opus, {"input_tokens": million}) == pytest.approx(4.0)
    assert cost_usd(opus, {"cache_creation_input_tokens": million}) == pytest.approx(5.0)
    assert cost_usd(opus, {"cache_read_input_tokens": million}) == pytest.approx(0.20)
    assert cost_usd(opus, {"output_tokens": million}) == pytest.approx(20.0)
    assert cost_usd(opus, {"input_tokens": 10, "cache_read_input_tokens": None}) == pytest.approx(
        4e-5
    )
    haiku = {"input_tokens": 60_000, "cache_read_input_tokens": 40_000, "output_tokens": 1000}
    assert cost_usd("claude-haiku-5-5", haiku) == pytest.approx(0.0069)
    haiku["input_tokens"] += 1  # over 100,000 prompt tokens, cached ones included: 5x
    assert cost_usd("claude-haiku-5-5", haiku) == pytest.approx(0.0345, rel=1e-4)


def test_the_daily_cap_stops_new_calls_and_survives_a_restart(tmp_path):
    big = {"input_tokens": 0, "output_tokens": 50_000}  # $1
    looks = [reply(("look", {"symbol": "A"}), usage=big)] * 2
    r = run(Api(*looks), tmp_path, cap=2.0)
    assert (r.outcome, r.transient) == ("failed", False)
    assert r.reason == "daily cap: $2.00 of $2.00 spent on models today" and r.turns == 3
    api = Api(reply(LONG))
    assert run(api, tmp_path, cap=2.0).outcome == "failed" and api.requests == []  # a new process
    assert run(api, tmp_path, cap=2.5).outcome == "decided"
    assert Journal(tmp_path).spent_today() == pytest.approx(2.0 + cost_usd(config.TRADER, USAGE))


def test_agents_side_by_side_share_one_cap(tmp_path):
    """Each its own process, e.g. one on paper and one live: the dollars are the same."""
    paper, live = Journal(tmp_path), Journal(tmp_path)
    paper.call({"cost_usd": 1.0})
    assert (paper.spent_today(), live.spent_today()) == (1.0, 1.0)
    live.call({"cost_usd": 0.5})
    paper.call({"cost_usd": 0.25})
    assert (paper.spent_today(), live.spent_today()) == (1.75, 1.75)
    api = Api(reply(LONG))
    assert run(api, tmp_path, cap=1.75).outcome == "failed" and api.requests == []


def test_a_line_still_being_written_is_counted_once_complete(tmp_path):
    j = Journal(tmp_path)
    j.call({"cost_usd": 1.0})
    with open(tmp_path / j._today() / "calls.jsonl", "a") as other:
        other.write('{"cost_usd"')
        other.flush()
        assert j.spent_today() == 1.0
        other.write(": 2.0}\n")
    assert j.spent_today() == 3.0


def test_long_lines_of_two_processes_do_not_mix(tmp_path):
    """A run's line can be hundreds of kB: written in pieces, two of them would interleave."""
    code = (
        "import sys; from pathlib import Path; from agents.journal import Journal\n"
        "j = Journal(Path(sys.argv[1]))\n"
        "for n in range(60): j.run({'who': sys.argv[2], 'text': sys.argv[2] * 300_000})"
    )
    env = {**os.environ, "PYTHONPATH": BACKEND_DIR}
    both = [
        subprocess.Popen([sys.executable, "-c", code, str(tmp_path), who], env=env) for who in "ab"
    ]
    assert [p.wait(timeout=60) for p in both] == [0, 0]
    rows = journal(tmp_path, "runs.jsonl")
    assert len(rows) == 120 and all(set(r["text"]) == {r["who"]} for r in rows)


def test_a_cost_that_cannot_be_saved_ends_the_run(tmp_path, monkeypatch):
    """Going on would spend money the cap never sees."""

    def full(self, row):
        raise OSError("No space left on device")

    monkeypatch.setattr(Journal, "call", full)
    desk = Desk()
    r = run(Api(reply(LONG)), tmp_path, desk)
    assert (r.outcome, r.reason) == (
        "failed",
        "OSError: No space left on device",
    ) and desk.done == []


def test_a_new_day_starts_at_zero(tmp_path, monkeypatch):
    j = Journal(tmp_path)
    j.call({"cost_usd": 3.0})
    assert j.spent_today() == 3.0
    monkeypatch.setattr(j, "_today", lambda: "2099-01-01")
    assert j.spent_today() == 0.0
    j.call({"cost_usd": 1.0})
    assert j.spent_today() == 1.0 and len(j.read("calls.jsonl", "2099-01-01")) == 1


def test_a_line_cut_short_by_a_crash_does_not_lose_the_rest(tmp_path):
    j = Journal(tmp_path)
    j.call({"cost_usd": 3.0})
    with open(tmp_path / j._today() / "calls.jsonl", "a") as f:
        f.write('{"cost_usd": 9')
    assert Journal(tmp_path).spent_today() == 3.0


def test_a_model_without_a_price_is_not_called(tmp_path):
    api = Api(reply(LONG))
    claude = Claude(Journal(tmp_path), client=api.client)
    r = asyncio.run(
        run_agent(claude, model="claude-new", system="s", prompt="p", tools=Desk().tools())
    )
    assert "claude-new has no price" in r.reason and api.requests == []


# --- the journal ---


def test_the_journal_holds_the_whole_run_and_no_key(tmp_path):
    api = Api(reply(("look", {"symbol": "T"})), reply(LONG))
    r = run(api, tmp_path)
    (row,) = journal(tmp_path, "runs.jsonl")
    assert (row["event"], row["id"], row["outcome"]) == ("e1", r.id, "decided")
    assert row["system"] == "You trade." and row["messages"][:3] == api.requests[1]["messages"]
    assert [c["name"] for c in row["tool_calls"]] == ["look", "decide"]
    calls = journal(tmp_path, "calls.jsonl")
    assert [c["run"] for c in calls] == [r.id, r.id] and calls[0]["usage"]["input_tokens"] == 1000
    assert api.headers[0]["authorization"] == "Bearer secret-key"
    assert "secret-key" not in "".join(p.read_text() for p in tmp_path.rglob("*.jsonl"))


# --- saved replies and simulated time ---


def test_a_saved_reply_is_free_and_the_same_again(tmp_path):
    saved = tmp_path / "replies"
    first = run(Api(reply(("look", {"symbol": "T"})), reply(LONG)), tmp_path, replies=saved)
    spent = Journal(tmp_path).spent_today()
    again = run(Api(), tmp_path, replies=saved, offline=True)
    assert again.messages == first.messages and again.result == first.result
    assert Journal(tmp_path).spent_today() == spent
    changed = run(Api(), tmp_path, Desk(T={"price": 11.0}), replies=saved, offline=True)
    assert changed.reason == "offline: no saved reply for this request"


def test_an_unusable_reply_is_not_saved(tmp_path):
    saved, bad = tmp_path / "replies", reply(LONG, stop="schema_enforcement_failed")
    assert run(Api(bad, reply(LONG)), tmp_path, replies=saved).outcome == "decided"
    assert run(Api(), tmp_path, replies=saved, offline=True).outcome == "decided"
    assert len(list(saved.iterdir())) == 1


def test_simulated_time_stands_still_while_the_model_thinks(tmp_path, monkeypatch):
    """Then it moves on by the seconds the reply took, and other timers fire in between."""
    api = Api(reply(("look", {"symbol": "T"})), reply(LONG), simulated=True)
    answer = api.client.messages.create

    def slow(**request):
        before = clock.monotonic()
        time.sleep(0.15)
        assert clock.monotonic() == before
        return answer(**request)

    monkeypatch.setattr(api.client.messages, "create", slow)
    ticks = []

    async def main():
        async def tick():
            while True:
                await asyncio.sleep(0.05)
                ticks.append(clock.monotonic())

        ticker = asyncio.create_task(tick())
        claude = Claude(Journal(tmp_path), client=api.client, replies=tmp_path / "replies")
        started = clock.monotonic()
        r = await run_agent(
            claude, model=config.TRADER, system="s", prompt="p", tools=Desk().tools()
        )
        ticker.cancel()
        return r, clock.monotonic() - started

    r, took = vclock.run(main(), 1_797_900_000.0)
    assert r.outcome == "decided" and 0.3 <= took < 1.0
    assert 5 <= len(ticks) < 25  # an awaited call would have let days of ticks through


def test_the_time_limit_holds_in_simulated_time(tmp_path):
    """A saved reply that took longer than the run may last counts as too slow."""
    saved = tmp_path / "replies"
    run(Api(reply(LONG)), tmp_path, replies=saved)
    (path,) = saved.iterdir()
    path.write_text(json.dumps(json.loads(path.read_text()) | {"seconds": 301.0}))
    claude = Claude(Journal(tmp_path), replies=saved, offline=True)
    desk = Desk()
    work = run_agent(
        claude, model=config.TRADER, system="You trade.", prompt="News.", tools=desk.tools()
    )
    r = vclock.run(work, 1_797_900_000.0)
    assert (r.outcome, r.reason) == ("no decision", "300 s used") and desk.done == []


# --- where it may be used ---


def test_the_backend_runs_without_the_agents_package():
    """The Docker image installs requirements.txt only, which has no Anthropic SDK."""
    code = "import sys, main; print(sorted({'agents', 'anthropic'} & set(sys.modules)))"
    env = {**os.environ, "PYTHONPATH": BACKEND_DIR}
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=BACKEND_DIR, env=env, capture_output=True, text=True
    )
    assert out.stdout.strip() == "[]", out.stderr[-500:]
