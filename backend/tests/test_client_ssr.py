"""BackendClient.ssr reads /market/ssr's `restricted`, None when unknown or unreachable."""

import asyncio

import httpx
import pytest

from utils import BackendClient


def _client(handler):
    client = BackendClient(log=lambda _: None)
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://t")
    return client


@pytest.mark.parametrize("restricted", [True, False, None])
def test_ssr_returns_the_endpoints_restricted_state(restricted):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        data = {"symbol": "AMD", "restricted": restricted, "carried_over": bool(restricted)}
        return httpx.Response(200, json={"success": True, "data": data})

    assert asyncio.run(_client(handler).ssr("AMD")) is restricted
    assert paths == ["/market/ssr/AMD"]


@pytest.mark.parametrize(
    "response",
    [httpx.Response(503, json={"success": False, "detail": "not connected"}), httpx.Response(500)],
)
def test_ssr_is_unknown_when_the_backend_fails(response):
    assert asyncio.run(_client(lambda request: response).ssr("AMD")) is None
