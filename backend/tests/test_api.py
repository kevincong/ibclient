"""API wiring tests: every route exists and the market endpoints keep their
response contract. Runs against the real FastAPI app over an in-process ASGI
transport with the service layer stubbed — no IBKR needed."""
import asyncio

import httpx

import main
from app.services.market_service import market_service


ROUTES = [
    ("GET", "/health"),
    ("GET", "/account/profile"),
    ("GET", "/account/portfolio"),
    ("GET", "/market/price/SPY"),
    ("GET", "/market/quote/SPY"),
    ("GET", "/market/history/SPY"),
    ("GET", "/orders/open"),
    ("GET", "/positions/"),
    ("GET", "/watchlist/"),
    ("POST", "/positions/close-all"),
    ("POST", "/orders/cancel/1"),
]


def _client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    )


def test_all_routes_are_wired():
    """Routes must exist (anything but 404). Most return 500 without an IB
    connection — that means the handler ran, which is what's asserted here."""
    async def run():
        async with _client() as client:
            for method, path in ROUTES:
                response = await client.request(method, path)
                assert response.status_code != 404, f"{method} {path} is not wired"

    asyncio.run(run())


def test_quote_endpoint_contract(monkeypatch):
    """/market/quote returns the bid/ask/last/spread_pct shape the algos
    price marketable limits from."""
    async def fake_quote(symbol):
        return {"symbol": symbol, "bid": 500.01, "ask": 500.03,
                "last": 500.02, "spread_pct": 0.00004}

    monkeypatch.setattr(market_service, "get_quote", fake_quote)

    async def run():
        async with _client() as client:
            response = await client.get("/market/quote/SPY")
            assert response.status_code == 200
            body = response.json()
            assert body["success"] is True
            assert set(body["data"]) == {"symbol", "bid", "ask", "last", "spread_pct"}
            assert body["data"]["bid"] == 500.01

    asyncio.run(run())


def test_price_endpoint_contract(monkeypatch):
    async def fake_price(symbol):
        return 123.45

    monkeypatch.setattr(market_service, "get_price", fake_price)

    async def run():
        async with _client() as client:
            response = await client.get("/market/price/AAPL")
            body = response.json()
            assert response.status_code == 200
            assert body["data"] == {"symbol": "AAPL", "price": 123.45}

    asyncio.run(run())
