"""The dashboard's requests against the real API: frontend/e2e-mock/requests.json is what the browser
tests assert each button sends to a simulated backend. Here every one must reach a real route and pass
its request model, unknown fields included (pydantic drops those silently), so those tests can't pass
on a request the backend would refuse. No handler runs: some start processes or place orders.

And no route is forgotten: refused.spec.js refuses each one the page uses and checks what the page says;
the others are named here with who uses them."""

import importlib
import inspect
import json
import pkgutil
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from pydantic import BaseModel
from starlette.routing import Match

import main
from app import api

MOCK = Path(__file__).resolve().parents[3] / "frontend/e2e-mock"
SENT = json.loads((MOCK / "requests.json").read_text())
# Routes that change something and that no dashboard button calls.
NOT_ON_THE_DASHBOARD = {
    "POST /options/strategy": "the dashboard previews, then sends the previewed legs (/options/order)",
    "POST /orders/on-close": "gap_continuation's closing-auction exits",
    "POST /watchlist/reload": "re-reads the watchlist files",
    "POST /news/tone": "the news algo (FinBERT's score of headlines)",
    "POST /news/second-look": "the news algo (Claude's buy / skip)",
}
# Routes that only read and that the page doesn't use: who does ("by hand": nothing here calls it but
# scripts/smoke.py; the MCP server calls the services, not the routes).
READ_BY_OTHERS = {
    "GET /allocator/size/{key}": "the algos (BackendClient.size_today)",
    "GET /": "by hand: says that the backend runs",
    "GET /account/portfolio": "by hand (the page reads /positions/)",
    "GET /market/contract/{symbol}": "top trade rate, gap continuation, the agent",
    "GET /market/flow/{symbol}": "by hand (BackendClient has it, no algo uses it now)",
    "GET /market/price/{symbol}": "SOXL/SOXS, news, the agent",
    "GET /market/rvol/{symbol}": "the agent",
    "GET /market/ssr/{symbol}": "top trade rate, gap continuation, the agent",
    "GET /fundamentals/{symbol}": "algos, MCP, research",
    "GET /short-interest/{symbol}": "algos, MCP, research",
    "GET /earnings/{symbol}": "algos, MCP, research",
    "GET /earnings/": "MCP, by hand",
    "GET /fundamentals/": "how fresh the table is: smoke.py, by hand",
    "GET /market/ticks/{symbol}": "the Tick Recorder",
    "GET /news/article/{provider_code}/{article_id}": "by hand",
    "GET /news/headlines/{symbol}": "the news algo, python -m backtest fetch --news",
    "GET /news/providers": "by hand",
    "GET /news/share-sales/{symbol}": "algos",
    "GET /options/positions": "the options algo",
    "GET /futures/markets": "by hand (read-only futures support, no algo yet)",
    "GET /futures/positions": "by hand",
    "GET /futures/chain/{root}": "by hand",
    "GET /futures/active/{root}": "by hand",
    "GET /futures/history/{con_id}": "by hand",
    "GET /futures/quote/{con_id}": "by hand",
    "GET /options/recommend/{symbol}": "by hand (the page reads /options/regime, which holds it)",
    "GET /orders/{order_id}": "the algos",
    "GET /watchlist/": "by hand",
    "GET /watchlist/most-active": "by hand",
    "GET /watchlist/scan-codes": "by hand",
    "GET /watchlist/{name}": "by hand",
}


def _api_routes() -> list:
    """Every route of the ``app.api`` routers (the app itself nests them in a private class)."""
    modules = [
        importlib.import_module(m.name) for m in pkgutil.iter_modules(api.__path__, "app.api.")
    ]
    return [route for m in modules if hasattr(m, "router") for route in m.router.routes]


ROUTES = _api_routes()


def _matching(method: str, path: str):
    scope = {"type": "http", "method": method, "path": path, "headers": []}
    return next((r for r in ROUTES if r.matches(scope)[0] == Match.FULL), None)


def _model(endpoint) -> type[BaseModel] | None:
    """The request model in the handler's signature (``Model`` or ``Model | None``)."""
    for parameter in inspect.signature(endpoint).parameters.values():
        for kind in getattr(parameter.annotation, "__args__", (parameter.annotation,)):
            if inspect.isclass(kind) and issubclass(kind, BaseModel):
                return kind
    return None


@pytest.mark.parametrize("name", SENT)
def test_the_backend_accepts_what_the_dashboard_sends(name):
    request = SENT[name]
    url = urlsplit(request["path"])
    route = _matching(request["method"], url.path)
    assert route, f"no route for {request['method']} {url.path}"
    parameters = inspect.signature(route.endpoint).parameters
    for key, _ in parse_qsl(url.query):
        assert key in parameters, f"{url.path} has no query parameter {key}"
    model = _model(route.endpoint)
    if request["body"] is None:
        optional = "req" in parameters and parameters["req"].default is not inspect.Parameter.empty
        assert model is None or optional, f"{url.path} needs a body"
        return
    assert model, f"{url.path} takes no body"
    assert set(request["body"]) <= set(model.model_fields)
    model.model_validate(request["body"])


def test_every_route_that_changes_something_is_tested_or_named():
    """A new order endpoint gets a browser test, or a line above saying why not."""
    sent = {
        (r["method"], _matching(r["method"], urlsplit(r["path"]).path).path) for r in SENT.values()
    }
    changing = {
        (method, route.path)
        for route in ROUTES
        for method in (route.methods or ()) & {"POST", "PUT", "PATCH", "DELETE"}
    }
    assert {f"{m} {p}" for m, p in changing - sent} == set(NOT_ON_THE_DASHBOARD)
    # and the routers read here are the ones the app serves
    assert {p for _, p in changing} <= set(main.app.openapi()["paths"])


def test_every_route_is_refused_once_in_the_browser_or_named():
    """What the page says when the backend can't answer is tested for each route it uses. A new route gets
    a line in refused.spec.js, or one above saying who uses it."""
    served = {
        f"{method.upper()} {path}": re.compile(
            f"{method.upper()} " + re.sub(r"\{\w+\}", "[^/]+", path) + "$"
        )
        for path, methods in main.app.openapi()["paths"].items()
        for method in methods
    }
    lines = re.findall(
        r"^  '((?:GET|POST|PUT|PATCH|DELETE) /[^']*)': (?:async )?[\[(]",
        (MOCK / "refused.spec.js").read_text(),
        re.M,
    )
    refused = set()
    for line in lines:
        found = [route for route, pattern in served.items() if pattern.match(line)]
        assert found, f"refused.spec.js names no real route: {line}"
        refused.add(
            min(found, key=lambda route: route.count("{"))
        )  # /market/depth/active before /{symbol}
    assert set(served) - refused == set(NOT_ON_THE_DASHBOARD) | set(READ_BY_OTHERS)
