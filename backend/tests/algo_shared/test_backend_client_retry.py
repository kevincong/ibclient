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


def test_a_stock_that_does_not_exist_is_an_answer_to_a_caller_who_says_so():
    """The agents ask about every company that files something: one unknown ticker is no failure (an
    error line, and an alert in Discord, every day), while a backend that can't answer is one."""

    def handler(request):
        unknown = request.url.path.endswith("/NOPE")
        return httpx.Response(404 if unknown else 503, json={"success": False, "detail": "x"})

    client, logged = _client(handler)
    assert asyncio.run(client.contract_info("NOPE", unknown={})) == {} and logged == []
    assert asyncio.run(client.contract_info("AAA", unknown={})) is None
    assert asyncio.run(client.contract_info("NOPE")) is None  # the other algos: as before
    assert [line[:34] for line in logged] == [
        "GET /market/contract/AAA failed: H",
        "GET /market/contract/NOPE failed: ",
    ]


def test_http_errors_are_not_retried_and_a_lost_post_is_resent_only_as_the_same_request(
    monkeypatch,
):
    """A POST whose answer is lost may have placed an order: it is resent with the same request id
    marked as a resend, which the backend answers from the first one (or refuses), never runs
    again (app/core/idempotency.py)."""
    from utils import client as client_mod

    monkeypatch.setattr(client_mod, "POST_RESEND_PAUSE", 0.0)
    calls = []

    def handler(request):
        calls.append((request.method, request.headers.get("x-request-id"),
                      request.headers.get("x-request-retry")))  # fmt: skip
        if request.method == "POST":
            raise httpx.ReadError("")
        return httpx.Response(500)

    client, logged = _client(handler)
    assert asyncio.run(client.get("/x")) is None
    assert asyncio.run(client.post("/orders/limit", {"symbol": "AAA"})) is None
    assert [c[0] for c in calls] == ["GET", "POST", "POST", "POST"]
    posts = calls[1:]
    assert len({rid for _, rid, _ in posts}) == 1 and posts[0][1]  # one request id
    assert [retry for _, _, retry in posts] == [None, "1", "1"]
    assert logged[0].startswith("GET /x failed: HTTPStatusError")
    assert logged[-1] == "POST /orders/limit failed: ReadError: "


def test_a_post_that_timed_out_gets_the_first_answer_on_its_resend(monkeypatch):
    from utils import client as client_mod

    monkeypatch.setattr(client_mod, "POST_RESEND_PAUSE", 0.0)
    seen = []

    def handler(request):
        seen.append((request.headers["x-request-id"], request.headers.get("x-request-retry")))
        if len(seen) == 1:
            raise httpx.ReadTimeout("")  # the backend still waiting for the fill
        return httpx.Response(200, json={"success": True, "data": {"orderId": 7, "filled": 5}})

    client, _ = _client(handler)
    out = asyncio.run(client.post("/orders/limit", {"symbol": "AAA"}))
    assert out["data"] == {"orderId": 7, "filled": 5}
    assert seen[0][0] == seen[1][0] and seen[1][1] == "1"


def test_a_post_that_never_connected_is_sent_again_unmarked(monkeypatch):
    from utils import client as client_mod

    monkeypatch.setattr(client_mod, "POST_RESEND_PAUSE", 0.0)
    seen = []

    def handler(request):
        seen.append(request.headers.get("x-request-retry"))
        if len(seen) == 1:
            raise httpx.ConnectError("refused")  # the backend restarting: nothing ran
        return httpx.Response(200, json={"success": True, "data": {}})

    client, _ = _client(handler)
    assert asyncio.run(client.close_symbol("AAA")) is True
    assert seen == [None, None]


def test_the_client_waits_longer_than_the_backends_slowest_order():
    from app.core.ib.ib_connection import REQUEST_TIMEOUT
    from app.services.orders.order_service import WAIT_FILL_TIMEOUT
    from utils import client as client_mod

    # a contract lookup (REQUEST_TIMEOUT), then the fill wait
    assert client_mod.POST_TIMEOUT_SECONDS > REQUEST_TIMEOUT + WAIT_FILL_TIMEOUT


def test_idle_connections_are_dropped_before_the_backend_drops_them():
    from utils import client

    # uvicorn's keep-alive timeout is 5 s (start.sh doesn't change it).
    assert client.KEEPALIVE_SECONDS < 5
    pool = BackendClient(log=print).http._transport._pool
    assert pool._keepalive_expiry == client.KEEPALIVE_SECONDS


def test_a_path_that_keeps_failing_is_logged_once_then_every_15_min_then_on_recovery(monkeypatch):
    """The backend without IB over a weekend: one line per outage, not one per poll."""
    from app.core import clock

    now = [1000.0]
    monkeypatch.setattr(clock, "monotonic", lambda: now[0])
    state = {"up": False}

    def handler(request):
        if state["up"]:
            return httpx.Response(200, json={"success": True, "data": []})
        return httpx.Response(503, request=request)

    client, logged = _client(handler)
    for _ in range(100):  # 100 polls 5 s apart: 495 s
        assert asyncio.run(client.get("/positions/")) is None
        now[0] += 5
    assert len(logged) == 1 and logged[0].startswith("GET /positions/ failed: HTTPStatusError")
    assert asyncio.run(client.get("/other")) is None  # another path logs its own first failure
    assert len(logged) == 2
    for _ in range(100):  # past 15 min since the first line: one summary
        asyncio.run(client.get("/positions/"))
        now[0] += 5
    assert len(logged) == 3 and "failed 1" in logged[2] and "repeats not logged" in logged[2]
    state["up"] = True
    assert asyncio.run(client.get("/positions/")) is not None
    assert logged[3].startswith("GET /positions/ answers again after 200 failures")
    assert asyncio.run(client.get("/positions/")) is not None and len(logged) == 4
    state["up"] = False
    asyncio.run(client.get("/positions/"))  # a new outage: logged at once again
    assert len(logged) == 5 and logged[4].startswith("GET /positions/ failed: HTTPStatusError")


def test_an_http_error_is_one_line_with_the_backends_detail():
    """news_sentiment 2026-12-03: httpx's text for a 504 is two lines, the second a link to MDN;
    that link became the run log's last line, which every error alert then quoted."""

    def handler(request):
        if request.url.path == "/news/headlines/JPM":
            return httpx.Response(
                504, json={"success": False, "detail": "IB did not answer\n in 30 s"}
            )
        return httpx.Response(503, text="<html>down</html>")

    client, logged = _client(handler)
    assert asyncio.run(client.get("/news/headlines/JPM")) is None
    assert asyncio.run(client.post("/orders/limit", {"symbol": "AAA"})) is None
    assert logged == [
        "GET /news/headlines/JPM failed: HTTPStatusError: 504 Gateway Timeout: IB did not answer in 30 s",
        "POST /orders/limit failed: HTTPStatusError: 503 Service Unavailable",
    ]
    assert not any("\n" in line or "mozilla" in line for line in logged)


def test_closing_a_symbol_already_flat_is_not_logged_as_a_failure():
    """ttr's session-end flatten 2026-12-01 15:55:02: SPCX's stop had just closed it, the close
    got 404 and the log line 'POST /positions/close/SPCX failed' raised an error alert. A 404 is
    logged without "failed" and still returns False (the caller re-reads positions)."""

    def handler(request):
        if request.url.path == "/positions/close/SPCX":
            return httpx.Response(
                404, json={"success": False, "detail": "No stock position found for symbol: SPCX"}
            )
        if request.url.path == "/positions/close/BAD":
            return httpx.Response(503, json={"success": False, "detail": "IB not connected"})
        return httpx.Response(200, json={"success": True, "data": {"orderId": 7}})

    client, logged = _client(handler)
    assert asyncio.run(client.close_symbol("SPCX")) is False
    assert asyncio.run(client.close_symbol("BAD")) is False
    assert asyncio.run(client.close_symbol("AAA")) is True
    assert client.close_outcome("SPCX") == "found no position (already flat?)"
    assert client.close_outcome("BAD") == "failed"
    assert logged == [
        "close SPCX: the account holds no SPCX position (already flat?)",
        "POST /positions/close/BAD failed: HTTPStatusError: 503 Service Unavailable: IB not connected",
    ]


def test_place_on_close_posts_moc_or_loc_with_the_stops_oca_group():
    import json

    sent = []

    def handler(request):
        sent.append((request.url.path, json.loads(request.content)))
        if len(sent) == 3:
            return httpx.Response(400, json={"success": False, "detail": "refused"})
        return httpx.Response(200, json={"success": True, "data": {"orderId": len(sent)}})

    client, _ = _client(handler)
    assert asyncio.run(client.place_on_close("AAA", "SELL", 5)) == {"orderId": 1}
    assert asyncio.run(client.place_on_close("AAA", "SELL", 5, 9.5, oca_group="g")) == {
        "orderId": 2
    }
    assert asyncio.run(client.place_on_close("AAA", "SELL", 5)) is None  # refused
    assert sent[0] == ("/orders/on-close", {"symbol": "AAA", "action": "SELL", "quantity": 5})
    assert sent[1][1] == {
        "symbol": "AAA",
        "action": "SELL",
        "quantity": 5,
        "limit_price": 9.5,
        "oca_group": "g",
    }
