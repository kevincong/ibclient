"""The dashboard's requests against the real API: frontend/e2e-mock/requests.json is what the browser
tests assert each button sends to a simulated backend. Here every one must reach a real route and pass
its request model, unknown fields included (pydantic drops those silently), so those tests can't pass
on a request the backend would refuse. No handler runs: some start processes or place orders."""

import importlib
import inspect
import json
import pkgutil
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from pydantic import BaseModel
from starlette.routing import Match

import main
from app import api

SENT = json.loads(
    (Path(__file__).resolve().parents[2] / "frontend/e2e-mock/requests.json").read_text()
)
# Routes that change something and that no dashboard button calls.
NOT_ON_THE_DASHBOARD = {
    "POST /options/strategy": "the dashboard previews, then sends the previewed legs (/options/order)",
    "POST /orders/on-close": "gap_continuation's closing-auction exits",
    "POST /watchlist/reload": "re-reads the watchlist files",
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
