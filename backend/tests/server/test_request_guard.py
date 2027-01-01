"""The API answers only its own host names, and refuses a state change sent by another site's page."""

import pytest

from app.core import request_guard as rg
from conftest import api_request

DEFAULT = [h for h in rg.DEFAULT_ALLOWED_HOSTS.split(",")]
CORS = ["http://localhost:5173"]


@pytest.mark.parametrize(
    "host, ok",
    [("localhost:8000", True), ("127.0.0.1:8000", True), ("[::1]:8000", True),
     ("mac.tailnet.ts.net", True), ("LOCALHOST:8000", True),
     ("evil.example:8000", False), ("ts.net", False), ("evilts.net", False),
     ("localhost.evil.example", False), ("", False)],
)  # fmt: skip
def test_host_allowlist(host, ok):
    assert rg.host_allowed(host, DEFAULT) is ok


@pytest.mark.parametrize(
    "method, host, origin, refused",
    [
        ("POST", "localhost:8000", None, None),  # a program: algos, scripts, curl
        ("POST", "localhost:5173", "http://localhost:5173", None),  # dashboard via the Vite proxy
        ("POST", "mac.tailnet.ts.net", "https://mac.tailnet.ts.net", None),  # phone, Tailscale
        ("POST", "localhost:8000", "http://localhost:5173", None),  # VITE_API_BASE_URL: CORS list
        ("GET", "localhost:8000", "https://evil.example", None),  # reads: CORS hides the answer
        ("POST", "localhost:8000", "https://evil.example", 403),
        ("DELETE", "localhost:8000", "https://evil.example", 403),
        ("POST", "localhost:8000", "null", 403),  # a sandboxed frame or file:// page
        (
            "GET",
            "rebound.evil.example:8000",
            "http://rebound.evil.example:8000",
            400,
        ),  # DNS rebinding
    ],
)
def test_refusal(method, host, origin, refused):
    out = rg.refusal(method, host, origin, CORS, DEFAULT)
    assert (out[0] if out else None) == refused


def test_allowed_hosts_from_the_environment(monkeypatch):
    monkeypatch.delenv("API_ALLOWED_HOSTS", raising=False)
    assert rg.allowed_hosts() == DEFAULT
    monkeypatch.setenv("API_ALLOWED_HOSTS", " host.docker.internal , .lan ")
    assert rg.allowed_hosts() == ["host.docker.internal", ".lan"]


def test_the_app_refuses_a_cross_site_cancel_all_before_it_runs(monkeypatch):
    """A page on another site can send `fetch("http://localhost:8000/orders/cancel-all",
    {method: "POST", mode: "no-cors"})`: no body, no preflight. It must not reach the route."""
    from app.services.orders.order_service import order_service

    ran = []

    async def cancel_all():
        ran.append(1)
        return {"requested": True}

    monkeypatch.setattr(order_service, "cancel_all_orders", cancel_all)
    r = api_request("POST", "/orders/cancel-all", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and r.json()["success"] is False and ran == []
    r = api_request("POST", "/orders/cancel-all")
    assert r.status_code == 200 and ran == [1]
    r = api_request("GET", "/health", headers={"Host": "rebound.evil.example"})
    assert r.status_code == 400
