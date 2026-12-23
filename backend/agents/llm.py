"""The only place the agents call Claude from: every call is priced, journaled and stops at the day's cap.

Replies are plain dicts, exactly as the API sent them: a conversation has to send the model's earlier
messages back unchanged, or the API refuses it.

In a backtest (``clock.simulated``) the call blocks instead of being awaited. Simulated time jumps to
the next timer whenever the loop waits, so an awaited second of thinking let 620 hours pass; blocked,
the clock stands still, and the seconds the reply took are then slept in simulated time.
"""

import asyncio
import hashlib
import json
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import anthropic

from agents.config import DAILY_CAP_USD, PRICES
from agents.journal import Journal
from app.core import clock

TIMEOUT_S = 180.0  # one attempt; the SDK makes up to two more
USABLE = ("tool_use", "end_turn")  # the stop reasons of a complete reply


class ModelFailed(Exception):
    """No usable reply, so no decision. ``transient``: the same request may work later."""

    def __init__(self, reason: str, transient: bool = False) -> None:
        super().__init__(reason)
        self.transient = transient


def cost_usd(model: str, usage: dict) -> float:
    """What a call cost, from the token counts of its reply."""
    price = PRICES[model]
    fresh, written, read, out = (
        int(usage.get(k) or 0)
        for k in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        )
    )
    long = price.long_prompt is not None and fresh + written + read > price.long_prompt
    dollars = (
        fresh * price.input
        + written * price.cache_write
        + read * price.cache_read
        + out * price.output
    )
    return dollars * (price.long_factor if long else 1.0) / 1e6


def _no_access(e: TypeError) -> Exception:
    """The SDK reports that nobody is signed in as a TypeError; any other one is a bug."""
    if "authentication" not in str(e):
        return e
    return ModelFailed("no Claude API access: sign in or set ANTHROPIC_API_KEY", transient=True)


class Claude:
    """``replies``: a folder of saved replies. A request seen before is answered from it, free and the
    same each time, so a replay can be run again. ``offline``: never call the API, so a backtest that
    meets a new request fails instead of spending."""

    def __init__(
        self,
        journal: Journal,
        cap_usd: float = DAILY_CAP_USD,
        replies: Path | None = None,
        offline: bool = False,
        client: Any = None,
    ) -> None:
        self.journal, self.cap_usd, self.replies, self.offline = journal, cap_usd, replies, offline
        self._client = client

    @property
    def capped(self) -> bool:
        return self.journal.spent_today() >= self.cap_usd

    async def problem(self, models: Sequence[str]) -> str | None:
        """Why these models can't be used; None when they can. Free: it only asks the API about them."""
        if self.offline or clock.simulated():
            return None
        client = self._client or anthropic.AsyncAnthropic(timeout=30, max_retries=1)
        for model in models:
            try:
                await client.models.retrieve(model)
            except TypeError as e:
                return str(_no_access(e))
            except anthropic.AnthropicError as e:
                return f"{model} can't be used: {type(e).__name__}: {e}"
        return None

    async def create(self, run_id: str, **request: Any) -> dict:
        """One Messages API reply, or ``ModelFailed``."""
        if request["model"] not in PRICES:
            raise ModelFailed(f"{request['model']} has no price in agents/config.py")
        saved = self._saved(request)
        if saved is None:
            saved = await self._paid(run_id, request)
        if clock.simulated():
            await asyncio.sleep(saved["seconds"])
        return saved["reply"]

    async def _paid(self, run_id: str, request: dict) -> dict:
        if self.offline:
            raise ModelFailed("offline: no saved reply for this request")
        if (spent := self.journal.spent_today()) >= self.cap_usd:
            raise ModelFailed(
                f"daily cap: ${spent:.2f} of ${self.cap_usd:.2f} spent on models today"
            )
        started = time.monotonic()  # real seconds, also when the clock is simulated
        message = await self._send(request)
        seconds = round(time.monotonic() - started, 2)
        reply: dict[str, Any] = message.to_dict()
        self.journal.call(
            {
                "time": clock.time(),
                "run": run_id,
                "model": request["model"],
                "stop_reason": reply["stop_reason"],
                "seconds": seconds,
                "usage": reply["usage"],
                "cost_usd": cost_usd(request["model"], reply["usage"]),
            }
        )
        saved = {"seconds": seconds, "reply": reply}
        # A reply nobody can use isn't kept: asking again has to reach the API.
        if self.replies is not None and reply["stop_reason"] in USABLE:
            self.replies.mkdir(parents=True, exist_ok=True)
            self._path(request).write_text(json.dumps(saved))
        return saved

    async def _send(self, request: dict) -> anthropic.types.Message:
        try:
            if clock.simulated():
                self._client = self._client or anthropic.Anthropic(timeout=TIMEOUT_S)
                return self._client.messages.create(**request)
            self._client = self._client or anthropic.AsyncAnthropic(timeout=TIMEOUT_S)
            return await self._client.messages.create(**request)
        except anthropic.APIConnectionError as e:  # a timeout too
            raise ModelFailed(f"Claude API unreachable: {type(e).__name__}", transient=True) from e
        except anthropic.APIStatusError as e:
            # Busy, down, signed out, out of credits: works again once that is over.
            transient = e.status_code in (401, 403, 408, 409, 429) or e.status_code >= 500
            transient = transient or "credit balance" in str(e)
            raise ModelFailed(f"Claude API error {e}", transient=transient) from e
        except anthropic.AnthropicError as e:
            ended = isinstance(e, anthropic.CredentialsError)  # the sign-in
            raise ModelFailed(f"Claude API: {type(e).__name__}: {e}", transient=ended) from e
        except TypeError as e:
            raise _no_access(e) from e

    def _path(self, request: dict) -> Path:
        assert self.replies is not None
        text = json.dumps(request, sort_keys=True)
        return self.replies / f"{hashlib.sha256(text.encode()).hexdigest()}.json"

    def _saved(self, request: dict) -> dict | None:
        if self.replies is None or not (path := self._path(request)).exists():
            return None
        return json.loads(path.read_text())
