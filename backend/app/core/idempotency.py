"""A POST resent with the same ``X-Request-Id`` gets the first one's answer; it never runs twice.

A client that lost a POST's answer (its timeout fired while the backend waited for a fill, or the
connection dropped) can't tell whether an order was placed. Without this, it reports a failure
while the order works on, and the fill never reaches the algo's ledger; sending the POST again
would place a second order. With it, the client resends with the same id and ``X-Request-Retry: 1``:

- the id is known: the stored answer is returned, after waiting for the first request if it is
  still running (it runs in its own task, so a client that went away doesn't cancel it);
- the id is unknown and marked as a resend: 409, nothing runs. The first request never arrived,
  or this process doesn't remember it (a backend restart in between): either way the caller
  reports a failure instead of risking a second order.

Only POSTs carrying the header are kept, the latest ``KEEP`` for ``KEEP_SECONDS``.
"""

import asyncio
import json
import re
import time
from collections import OrderedDict

KEEP = 1000
KEEP_SECONDS = 900.0
_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


class _Answer:
    def __init__(self) -> None:
        self.done = asyncio.Event()
        self.start: dict | None = None
        self.body: list[bytes] = []
        self.at = time.monotonic()
        self.task: asyncio.Task | None = None  # held so the running request isn't collected


class IdempotentPosts:
    """ASGI middleware (``app.add_middleware(IdempotentPosts)``)."""

    def __init__(self, app) -> None:
        self.app = app
        self.answers: OrderedDict[str, _Answer] = OrderedDict()

    def _prune(self) -> None:
        """Forget finished answers older than KEEP_SECONDS, and the oldest finished ones past
        KEEP; one still running is always kept (a resend waits on it)."""
        now = time.monotonic()
        for key in list(self.answers):
            answer = self.answers[key]
            if answer.done.is_set() and (
                now - answer.at >= KEEP_SECONDS or len(self.answers) > KEEP
            ):
                self.answers.pop(key)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        rid = headers.get(b"x-request-id", b"").decode("latin-1")
        if not _ID.match(rid):
            return await self.app(scope, receive, send)
        key = f"{scope.get('path')}|{rid}"
        answer = self.answers.get(key)
        if answer is None:
            if headers.get(b"x-request-retry") == b"1":
                return await _send_json(send, 409, "request id unknown here: it may have run "
                                        "before a backend restart, check open orders and fills")  # fmt: skip
            answer = self.answers[key] = _Answer()
            self._prune()
            answer.task = asyncio.get_running_loop().create_task(self._run(answer, scope, receive))
        await answer.done.wait()
        await send(answer.start)
        await send({"type": "http.response.body", "body": b"".join(answer.body)})

    async def _run(self, answer: _Answer, scope, receive) -> None:
        async def capture(message) -> None:
            if message["type"] == "http.response.start":
                answer.start = message
            elif message["type"] == "http.response.body":
                answer.body.append(message.get("body", b""))

        try:
            await self.app(scope, receive, capture)
        except Exception as e:  # the app's own error middleware normally answers first
            answer.start, answer.body = _json_start(500), [_json_body(f"request failed: {e}")]
        finally:
            if answer.start is None:
                answer.start, answer.body = _json_start(500), [_json_body("no response")]
            answer.at = time.monotonic()
            answer.done.set()


def _json_body(detail: str) -> bytes:
    return json.dumps({"success": False, "detail": detail}).encode()


def _json_start(status: int) -> dict:
    return {
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json")],
    }


async def _send_json(send, status: int, detail: str) -> None:
    await send(_json_start(status))
    await send({"type": "http.response.body", "body": _json_body(detail)})
