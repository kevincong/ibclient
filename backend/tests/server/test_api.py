"""API wiring tests: every route exists and the market endpoints keep their
response contract. Runs against the real FastAPI app over an in-process ASGI
transport with the service layer stubbed — no IBKR needed."""

from app.services.market.market_service import market_service
from conftest import api_request

ROUTES = [
    ("GET", "/health"),
    ("GET", "/account/profile"),
    ("GET", "/account/portfolio"),
    ("GET", "/account/pnl"),
    ("GET", "/market/price/SPY"),
    ("GET", "/market/quote/SPY"),
    ("GET", "/market/history/SPY"),
    ("GET", "/market/depth/SPY"),
    ("GET", "/market/ticks/SPY"),
    ("GET", "/market/contract/SPY"),
    ("GET", "/market/flow/SPY"),
    ("GET", "/market/rvol/SPY"),
    ("GET", "/algos/"),
    ("GET", "/orders/open"),
    ("GET", "/orders/executions"),
    ("GET", "/orders/7"),
    ("GET", "/positions/"),
    ("GET", "/watchlist/"),
    ("POST", "/positions/close-all"),
    ("POST", "/orders/cancel/1"),
    ("POST", "/orders/cancel-all"),
]


def test_all_routes_are_wired():
    """Routes must exist (anything but 404). Without an IB connection most
    return 503 — that means the handler ran, which is what's asserted here."""
    for method, path in ROUTES:
        assert api_request(method, path).status_code != 404, f"{method} {path} is not wired"


def test_quote_endpoint_contract(monkeypatch):
    """/market/quote returns the bid/ask/last/spread_pct shape the algos
    price marketable limits from."""

    async def fake_quote(symbol):
        return {
            "symbol": symbol,
            "bid": 500.01,
            "ask": 500.03,
            "last": 500.02,
            "spread_pct": 0.00004,
        }

    monkeypatch.setattr(market_service, "get_quote", fake_quote)

    response = api_request("GET", "/market/quote/SPY")
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert {"symbol", "bid", "ask", "last", "spread_pct"} <= set(body["data"])
    assert body["data"]["bid"] == 500.01


def test_depth_endpoint_contract(monkeypatch):
    """/market/depth returns the bids/asks ladder the order-flow algo reads."""

    async def fake_depth(symbol, num_rows=5, smart_depth=True):
        return {
            "symbol": symbol,
            "bids": [{"price": 500.01, "size": 800}, {"price": 500.00, "size": 600}],
            "asks": [{"price": 500.03, "size": 300}, {"price": 500.04, "size": 400}],
        }

    monkeypatch.setattr(market_service, "get_depth", fake_depth)

    response = api_request("GET", "/market/depth/SPY?num_rows=2")
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert set(body["data"]) == {"symbol", "bids", "asks"}
    assert body["data"]["bids"][0] == {"price": 500.01, "size": 800}
    assert len(body["data"]["asks"]) == 2


def test_ticks_endpoint_passes_since_and_limit(monkeypatch):
    seen = {}

    async def fake_ticks(symbol, since=0, limit=20000):
        seen.update(symbol=symbol, since=since, limit=limit)
        return {"symbol": symbol, "seq": 7, "dropped": 0, "ticks": []}

    monkeypatch.setattr(market_service, "get_ticks", fake_ticks)
    response = api_request("GET", "/market/ticks/spy?since=5&limit=100")
    assert response.status_code == 200 and response.json()["data"]["seq"] == 7
    assert seen == {"symbol": "SPY", "since": 5, "limit": 100}
    assert api_request("GET", "/market/ticks/SPY?limit=0").status_code == 422


def test_price_endpoint_contract(monkeypatch):
    async def fake_price(symbol):
        return 123.45

    monkeypatch.setattr(market_service, "get_price", fake_price)

    response = api_request("GET", "/market/price/aapl")
    assert response.status_code == 200
    assert response.json()["data"] == {"symbol": "AAPL", "price": 123.45}
