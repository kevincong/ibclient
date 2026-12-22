"""Routes no other in-process test called (measured 2026-12-21): what each hands to its service, the
input it refuses, and how a service's error comes back. Over the real app; no IBKR."""

import pytest

from app.core.errors import BadRequestError, NotConnectedError, NotFoundError
from app.services.news_service import news_service
from app.services.option_service import option_service
from app.services.order_service import order_service
from app.services.position_service import position_service
from app.services.watchlist_service import watchlist_service
from conftest import api_request


@pytest.fixture
def stub(monkeypatch):
    """Replace a service method: records its calls, answers ``{"orderId": 7}`` or raises."""

    def replace(service, name, answer=None, error=None):
        calls = []

        async def method(*args, **kwargs):
            calls.append((args, kwargs))
            if error:
                raise error
            return {"orderId": 7} if answer is None else answer

        monkeypatch.setattr(service, name, method)
        return calls

    return replace


def test_quick_order_passes_the_symbol_and_side(stub):
    calls = stub(order_service, "place_quick_order")
    r = api_request("POST", "/orders/quick", json={"symbol": "aapl", "action": "buy"})
    assert (r.status_code, r.json()) == (200, {"success": True, "data": {"orderId": 7}})
    assert calls == [(("AAPL", "BUY"), {})]


def test_trailing_stop_passes_the_trail_and_its_defaults(stub):
    calls = stub(order_service, "place_trailing_stop_order")
    body = {"symbol": "AAPL", "action": "SELL", "quantity": 10, "trailing_percent": 2.5}
    assert api_request("POST", "/orders/trailing-stop", json=body).status_code == 200
    more = {"stop_price": 190, "tif": "gtc", "outside_rth": True}
    assert api_request("POST", "/orders/trailing-stop", json=body | more).status_code == 200
    assert calls == [
        (("AAPL", "SELL", 10, 2.5, None), {"tif": "DAY", "outside_rth": False}),
        (("AAPL", "SELL", 10, 2.5, 190), {"tif": "GTC", "outside_rth": True}),
    ]


def test_option_strategy_order_passes_its_price_and_risk_limits(stub):
    calls = stub(option_service, "place_strategy")
    body = {"symbol": "SPY", "strategy": "iron_condor", "max_risk": 300, "limit_price": -1.2}
    assert api_request("POST", "/options/strategy", json=body).status_code == 200
    ((args, kwargs),) = calls
    assert args == ("SPY", "iron_condor", 1, None, None, None)
    assert kwargs == {
        "price_mode": "mid",
        "limit_price": -1.2,
        "tif": "DAY",
        "wait_fill": False,
        "max_risk": 300,
        "allow_undefined_risk": False,  # unlimited risk only when asked for
    }


ORDER = {"symbol": "AAPL", "action": "SELL", "quantity": 10}


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/orders/quick", {"symbol": "AAPL", "action": "HOLD"}),
        ("/orders/quick", {"action": "BUY"}),
        ("/orders/trailing-stop", ORDER),
        ("/orders/trailing-stop", ORDER | {"trailing_percent": 0}),
        ("/orders/trailing-stop", ORDER | {"trailing_percent": 100}),
        ("/orders/trailing-stop", ORDER | {"trailing_percent": 2, "quantity": 0}),
        ("/orders/trailing-stop", ORDER | {"trailing_percent": 2, "tif": "FOREVER"}),
        ("/options/strategy", {"symbol": "SPY", "strategy": "no_such_strategy"}),
        ("/options/strategy", {"symbol": "SPY", "quantity": 0}),
        ("/options/strategy", {"symbol": "SPY", "limit_price": 0}),
        ("/options/strategy", {"symbol": "SPY", "expiry": "2026-12-18"}),
    ],
)
def test_bad_orders_are_refused_before_the_service(stub, path, body):
    calls = [
        stub(order_service, "place_quick_order"),
        stub(order_service, "place_trailing_stop_order"),
        stub(option_service, "place_strategy"),
    ]
    r = api_request("POST", path, json=body)
    assert r.status_code == 422
    assert r.json()["success"] is False and isinstance(r.json()["detail"], str)
    assert calls == [[], [], []]


@pytest.mark.parametrize(
    ("service", "method", "path", "body"),
    [
        (order_service, "place_quick_order", "/orders/quick", {"symbol": "A", "action": "BUY"}),
        (
            order_service,
            "place_trailing_stop_order",
            "/orders/trailing-stop",
            ORDER | {"trailing_percent": 2},
        ),
        (option_service, "place_strategy", "/options/strategy", {"symbol": "SPY"}),
        (position_service, "close_position", "/positions/close/AAPL", None),
    ],
)
@pytest.mark.parametrize(
    ("error", "status"), [(BadRequestError("no"), 400), (NotConnectedError("down"), 503)]
)
def test_a_service_error_keeps_its_status_and_reason(
    stub, service, method, path, body, error, status
):
    stub(service, method, error=error)
    r = api_request("POST", path, json=body)
    assert (r.status_code, r.json()["detail"]) == (status, str(error))


def test_close_position_upper_cases_the_symbol(stub):
    calls = stub(position_service, "close_position")
    assert api_request("POST", "/positions/close/aapl").status_code == 200
    assert calls == [(("AAPL",), {})]


def test_news_routes(stub):
    providers = stub(news_service, "get_providers", answer=[{"code": "BRFG"}])
    headlines = stub(news_service, "get_headlines", answer=[])
    article = stub(news_service, "get_article", error=NotFoundError("no such article"))
    assert api_request("GET", "/news/providers").json()["data"] == [{"code": "BRFG"}]
    assert api_request("GET", "/news/headlines/aapl?total_results=5").json()["data"] == []
    assert api_request("GET", "/news/headlines/AAPL?total_results=301").status_code == 422
    assert api_request("GET", "/news/article/BRFG/BRFG$1").status_code == 404
    assert providers == [((), {})] and article == [(("BRFG", "BRFG$1"), {})]
    ((args, kwargs),) = headlines  # the refused one never got there
    assert args == ("AAPL",) and kwargs["total_results"] == 5


def test_root_and_watchlist_reload(monkeypatch):
    assert api_request("GET", "/").status_code == 200
    reloaded = []
    monkeypatch.setattr(watchlist_service, "reload_config", lambda: reloaded.append(1))
    assert api_request("POST", "/watchlist/reload").status_code == 200
    assert reloaded == [1]
