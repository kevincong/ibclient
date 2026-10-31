"""Core backend behavior: session calendar, error-to-status mapping, input
normalization/validation, and the health report."""
import asyncio
from datetime import datetime

import httpx

import main
from app.core import market_calendar as mc
from app.services.order_service import order_service
from app.services.watchlist_service import watchlist_service


def ny(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=mc.NY)


def test_session_calendar():
    # Regular Thursday.
    assert mc.session(ny(2026, 10, 29, 3, 59)) == "OVERNIGHT"
    assert mc.session(ny(2026, 10, 29, 4, 0)) == "EXT"
    assert mc.session(ny(2026, 10, 29, 9, 30)) == "RTH"
    assert mc.session(ny(2026, 10, 29, 16, 0)) == "EXT"
    assert mc.session(ny(2026, 10, 29, 20, 0)) == "OVERNIGHT"
    # Weekend: Friday night through Sunday 20:00 closed; Sunday night trades.
    assert mc.session(ny(2026, 10, 30, 20, 0)) == "CLOSED"
    assert mc.session(ny(2026, 10, 31, 12, 0)) == "CLOSED"
    assert mc.session(ny(2026, 11, 1, 19, 59)) == "CLOSED"
    assert mc.session(ny(2026, 11, 1, 20, 0)) == "OVERNIGHT"
    # Thanksgiving: closed all day, and the night before it too.
    assert mc.session(ny(2026, 11, 25, 20, 30)) == "CLOSED"
    assert mc.session(ny(2026, 11, 26, 11, 0)) == "CLOSED"
    assert mc.session(ny(2026, 11, 26, 20, 0)) == "OVERNIGHT"
    # Day after Thanksgiving: 13:00 early close, extended hours until 17:00.
    assert mc.session(ny(2026, 11, 27, 12, 59)) == "RTH"
    assert mc.session(ny(2026, 11, 27, 13, 0)) == "EXT"
    assert mc.session(ny(2026, 11, 27, 17, 0)) == "CLOSED"
    assert not mc.is_rth(ny(2026, 11, 26, 11, 0))


def test_algo_order_flags():
    import algo_common
    assert algo_common.order_flags("RTH")["outside_rth"] is False
    assert algo_common.order_flags("EXT") == {"outside_rth": True, "tif": "DAY", "exchange": "SMART"}
    assert algo_common.order_flags("OVERNIGHT")["exchange"] == "OVERNIGHT"


def _request(method, path, **kwargs):
    async def run():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, **kwargs)
    return asyncio.run(run())


def test_not_connected_maps_to_503_envelope():
    response = _request("GET", "/positions/")
    assert response.status_code == 503
    assert response.json()["success"] is False
    assert "Not connected" in response.json()["detail"]


def test_unexpected_error_maps_to_500_envelope(monkeypatch):
    async def boom(limit=20):
        raise RuntimeError("kaboom")
    monkeypatch.setattr(watchlist_service, "get_most_active", boom)
    response = _request("GET", "/watchlist/most-active")
    assert response.status_code == 500
    assert response.json() == {"success": False, "detail": "kaboom"}


def test_order_input_is_normalized_and_validated(monkeypatch):
    calls = []

    async def fake_market(symbol, action, quantity):
        calls.append((symbol, action, quantity))
        return {"orderId": 1}
    monkeypatch.setattr(order_service, "place_market_order", fake_market)

    ok = _request("POST", "/orders/market", json={"symbol": " aapl", "action": "buy", "quantity": 3})
    assert ok.status_code == 200 and calls == [("AAPL", "BUY", 3)]

    bad = _request("POST", "/orders/market", json={"symbol": "AAPL", "action": "HOLD", "quantity": 3})
    assert bad.status_code == 422 and len(calls) == 1


def test_watchlist_uses_standard_envelope(monkeypatch):
    monkeypatch.setattr(watchlist_service, "get_watchlist", lambda name: [])
    missing = _request("GET", "/watchlist/nope")
    assert missing.status_code == 404 and missing.json()["success"] is False

    async def scan(limit=20):
        return ["NVDA", "TSLA"]
    monkeypatch.setattr(watchlist_service, "get_top_trade_rate", scan)
    body = _request("GET", "/watchlist/top-trade-rate").json()
    assert body == {"success": True, "data": {"name": "top-trade-rate", "symbols": ["NVDA", "TSLA"]}}


def test_health_reports_ib_connection():
    body = _request("GET", "/health").json()
    assert body["ib_connected"] is False and body["status"] == "degraded"
