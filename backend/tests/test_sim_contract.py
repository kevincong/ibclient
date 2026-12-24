"""The simulated backend answers in the same shape as the real one (backtest/server.py vs app/api).

Every real route answers inside the ``{"success": ..., "data": ...}`` envelope except the ones
in app/api/health.py. A simulated answer in another shape is read differently by the algos in a
backtest: the simulated /health came wrapped until 2026-12-03, so top trade rate read no account
mode and applied its live-only daily loss limit in every backtest.
"""

import ast
import asyncio
import glob
import os

from backtest.server import SimHTTP

API = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "api")


def _routes():
    """(module, path, enveloped) for every route handler in app/api: enveloped when each of its
    returns is ``ok(...)`` or a dict literal carrying "success"."""
    out = []
    for f in sorted(glob.glob(os.path.join(API, "*.py"))):
        with open(f) as fh:
            tree = ast.parse(fh.read())
        prefix = ""
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and ast.unparse(node.value).startswith("APIRouter("):
                for kw in node.value.keywords:
                    if kw.arg == "prefix":
                        prefix = kw.value.value
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            decs = [
                d for d in fn.decorator_list
                if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                and getattr(d.func.value, "id", "") == "router"
            ]  # fmt: skip
            if not decs:
                continue
            rets = [
                n.value for n in ast.walk(fn) if isinstance(n, ast.Return) and n.value is not None
            ]
            wrapped = all(
                (isinstance(v, ast.Call) and getattr(v.func, "id", "") == "ok")
                or (
                    isinstance(v, ast.Dict)
                    and any(getattr(k, "value", None) == "success" for k in v.keys)
                )
                for v in rets
            )
            path = prefix + (decs[0].args[0].value if decs[0].args else "")
            out.append((os.path.basename(f), path, wrapped))
    return out


def test_only_the_health_module_answers_without_the_envelope():
    flat = {(m, p) for m, p, wrapped in _routes() if not wrapped}
    assert flat == {("health.py", "/"), ("health.py", "/health")}
    assert len(_routes()) > 50  # the parse found the API, not an empty folder


class _Echo:
    def trouble(self, path):
        return None

    async def handle(self, method, path, params, json, headers):
        return {"answer": path}


def test_the_simulator_wraps_exactly_where_the_real_api_does():
    http = SimHTTP(_Echo())
    flat = {p for _m, p, wrapped in _routes() if not wrapped}
    for path in ("/health", "/positions/", "/orders/open", "/market/quote/SPY", "/account/pnl",
                 "/orders/executions", "/watchlist/top-trade-rate", "/news/headlines/AAPL"):  # fmt: skip
        body = asyncio.run(http.get(path)).json()
        if path in flat:
            assert body == {"answer": path}, path
        else:
            assert body == {"success": True, "data": {"answer": path}}, path
