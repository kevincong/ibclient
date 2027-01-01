"""A POST resent with the same X-Request-Id gets the first one's answer and never runs twice."""

import asyncio
import json

import pytest

from app.core import idempotency
from app.core.idempotency import IdempotentPosts
from conftest import api_request


class Downstream:
    """An ASGI app that counts its runs; ``gate`` holds each run until set."""

    def __init__(self):
        self.runs = 0
        self.gate = asyncio.Event()
        self.gate.set()

    async def __call__(self, scope, receive, send):
        self.runs += 1
        n = self.runs
        await self.gate.wait()
        body = json.dumps({"run": n}).encode()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})  # fmt: skip
        await send({"type": "http.response.body", "body": body})


async def call(app, method="POST", path="/orders/limit", rid="req-0001", retry=False):
    headers = [(b"x-request-id", rid.encode())] if rid else []
    if retry:
        headers.append((b"x-request-retry", b"1"))
    scope = {"type": "http", "method": method, "path": path, "headers": headers}
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    status = sent[0]["status"]
    return status, json.loads(b"".join(m.get("body", b"") for m in sent[1:]))


def test_a_resend_while_the_first_still_runs_waits_for_its_answer():
    async def run():
        down = Downstream()
        down.gate.clear()  # the first request waits for its fill
        app = IdempotentPosts(down)
        first = asyncio.create_task(call(app))
        await asyncio.sleep(0)
        resend = asyncio.create_task(call(app, retry=True))
        await asyncio.sleep(0.01)
        assert down.runs == 1 and not resend.done()
        down.gate.set()
        assert await first == await resend == (200, {"run": 1})
        assert await call(app, retry=True) == (200, {"run": 1})  # later: the stored answer
        assert down.runs == 1

    asyncio.run(run())


def test_the_first_request_finishes_after_its_client_went_away():
    async def run():
        down = Downstream()
        down.gate.clear()
        app = IdempotentPosts(down)
        first = asyncio.create_task(call(app))
        await asyncio.sleep(0.01)
        first.cancel()  # the client's timeout: its connection closes
        await asyncio.sleep(0)
        down.gate.set()
        assert await call(app, retry=True) == (200, {"run": 1})
        assert down.runs == 1

    asyncio.run(run())


def test_an_unknown_resend_is_refused_and_runs_nothing():
    async def run():
        down = Downstream()
        app = IdempotentPosts(down)
        status, body = await call(app, retry=True)
        assert status == 409 and body["success"] is False and down.runs == 0

    asyncio.run(run())


def test_only_posts_with_an_id_are_kept_per_path():
    async def run():
        down = Downstream()
        app = IdempotentPosts(down)
        await call(app, rid=None)
        await call(app, rid=None)  # no id: each runs
        await call(app, method="GET")
        await call(app, method="GET")  # reads aren't kept
        await call(app, rid="bad id!")  # not an id: runs, not kept
        await call(app)
        await call(app, path="/orders/stop")  # same id on another path: another request
        assert down.runs == 7

    asyncio.run(run())


def test_old_answers_are_forgotten_but_a_running_one_is_kept(monkeypatch):
    monkeypatch.setattr(idempotency, "KEEP", 2)

    async def run():
        down = Downstream()
        app = IdempotentPosts(down)
        for i in range(3):
            await call(app, rid=f"req-done{i}")
        assert list(app.answers) == ["/orders/limit|req-done1", "/orders/limit|req-done2"]
        monkeypatch.setattr(idempotency, "KEEP", 1)
        down.gate.clear()
        running = asyncio.create_task(call(app, rid="req-running"))
        await asyncio.sleep(0.01)
        assert list(app.answers) == ["/orders/limit|req-running"]
        late = asyncio.create_task(
            call(app, rid="req-late01")
        )  # past KEEP: the running one is oldest
        await asyncio.sleep(0.01)
        assert "/orders/limit|req-running" in app.answers
        down.gate.set()
        await running
        await late

    asyncio.run(run())


@pytest.mark.parametrize("retry", [False, True])
def test_the_app_runs_a_resent_cancel_all_once(monkeypatch, retry):
    from app.services.orders.order_service import order_service

    ran = []

    async def cancel_all():
        ran.append(1)
        return {"requested": True, "n": len(ran)}

    monkeypatch.setattr(order_service, "cancel_all_orders", cancel_all)
    rid = f"req-cancelall-{retry}"
    first = api_request("POST", "/orders/cancel-all", headers={"X-Request-Id": rid})
    again = api_request("POST", "/orders/cancel-all",
                        headers={"X-Request-Id": rid, **({"X-Request-Retry": "1"} if retry else {})})  # fmt: skip
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json() and ran == [1]
