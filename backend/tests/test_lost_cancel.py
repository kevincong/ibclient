"""BackendClient.cancel keeps asking while the backend can't take the request. It asked once: a cancel lost to
a backend restart left the order working, and most callers never look at it again."""

import asyncio

import httpx
import pytest

import utils.client as client


@pytest.fixture
def ask(broker, monkeypatch):
    """``ask(*troubles)``: a client whose first cancel requests fail with these (a status or an error);
    ``ask.sent`` counts the requests, ``ask.lines`` has its log."""
    monkeypatch.setattr(client, "CANCEL_SEND_PAUSE", 0)
    monkeypatch.setattr(client, "POST_RESENDS", 0)
    answer = broker.handler

    def make(*troubles):
        make.sent, make.lines, left = 0, [], list(troubles)

        def handler(request):
            if request.url.path.startswith("/orders/cancel/"):
                make.sent += 1
                if left and (
                    trouble := left.pop(0) if len(left) > 1 or troubles[-1:] != (...,) else 503
                ):
                    if isinstance(trouble, Exception):
                        raise trouble
                    return httpx.Response(trouble, json={"detail": "TWS is away"})
            return answer(request)

        broker.handler = handler
        c = client.BackendClient(make.lines.append, owner="orb")
        c.http = broker.client()
        return c

    return make


@pytest.mark.parametrize(
    "trouble", [503, 504, httpx.ConnectError("down"), httpx.ReadTimeout("slow")]
)
def test_a_cancel_that_got_lost_is_sent_again(broker, ask, trouble):
    asyncio.run(ask(trouble, trouble).cancel(7))
    assert broker.cancelled == [7] and ask.sent == 3
    assert not any("failed: HTTP" in line for line in ask.lines)


def test_a_restart_in_the_middle_of_it_doesnt_lose_it(broker, ask, monkeypatch):
    """The connection drops, and the new backend doesn't know the request that is sent again (409)."""
    monkeypatch.setattr(client, "POST_RESENDS", 1)
    monkeypatch.setattr(client, "POST_RESEND_PAUSE", 0)
    asyncio.run(ask(httpx.ReadError("dropped"), 409).cancel(7))
    assert broker.cancelled == [7] and ask.sent == 3


def test_one_the_backend_refuses_is_not(broker, ask):
    asyncio.run(ask(400).cancel(7))
    assert broker.cancelled == [] and ask.sent == 1 and "TWS is away" in ask.lines[-1]


def test_it_gives_up_after_a_while(broker, ask, monkeypatch):
    monkeypatch.setattr(client, "CANCEL_SEND_SECONDS", 0.05)
    asyncio.run(ask(503, ...).cancel(7))
    assert broker.cancelled == [] and ask.sent > 1
    assert ask.lines[-1].startswith("POST /orders/cancel/7 failed: HTTPStatusError: 503")


def test_the_rest_of_an_entry_doesnt_work_on(broker, ask):
    broker.fill_qty = 4
    result = asyncio.run(ask(503).fill_limit("AAPL", "BUY", 10, 100.0))
    assert result["filled"] == 4 and broker.cancelled == [broker.orders[0]["orderId"]]
