"""BackendClient resends a GET whose kept-alive connection the server dropped."""

import asyncio

import httpx

from utils import BackendClient


def _client(handler):
    logged = []
    client = BackendClient(log=logged.append)
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://t")
    return client, logged


def test_get_is_sent_again_once_after_a_dropped_connection():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            raise httpx.ReadError("")  # the server closed the idle connection
        return httpx.Response(200, json={"success": True, "data": {"bid": 1.0}})

    client, logged = _client(handler)
    assert asyncio.run(client.quote("AAA")) == {"bid": 1.0}
    assert calls == ["/market/quote/AAA"] * 2 and logged == []


def test_get_gives_up_after_the_second_drop_and_names_the_error():
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

    client, logged = _client(handler)
    assert asyncio.run(client.get("/market/quote/AAA")) is None
    assert len(calls) == 2
    assert logged == [
        "GET /market/quote/AAA failed: RemoteProtocolError: "
        "Server disconnected without sending a response."
    ]


def test_http_errors_and_posts_are_not_retried():
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "POST":
            raise httpx.ReadError("")
        return httpx.Response(500)

    client, logged = _client(handler)
    assert asyncio.run(client.get("/x")) is None
    assert asyncio.run(client.post("/orders/limit", {"symbol": "AAA"})) is None
    assert calls == ["GET", "POST"]  # an order is never sent twice
    assert logged[0].startswith("GET /x failed: HTTPStatusError") and logged[1] == (
        "POST /orders/limit failed: ReadError: "
    )


def test_idle_connections_are_dropped_before_the_backend_drops_them():
    from utils import client

    # uvicorn's keep-alive timeout is 5 s (start.sh doesn't change it).
    assert client.KEEPALIVE_SECONDS < 5
    pool = BackendClient(log=print).http._transport._pool
    assert pool._keepalive_expiry == client.KEEPALIVE_SECONDS
