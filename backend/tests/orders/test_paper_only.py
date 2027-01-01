"""An agent (an algo whose trades a language model decides, key ``agent_...``) trades a paper account
only. The backend enforces it where every new order passes, ``ib_connection.order_ib``, so no tool,
prompt or setting of the agent can get around it. Fake IB: nothing is sent anywhere."""

import ast
import asyncio

import pytest

from app.core import paths
from app.core.errors import PaperOnlyError
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection
from app.core.orders import order_tags
from app.core.orders.order_tags import ORDER_REF, paper_only
from app.services.algos import algo_service as algo_module
from app.services.market.option_service import option_service
from conftest import api_request
from tests.market.test_options import opt_ib  # noqa: F401 (fixture)
from tests.orders.test_close_safety import AAPL, _order, broker  # noqa: F401 (fixture)
from tests.orders.test_services import FakeTrade, _pos
from tests.server.test_algos_api import _wait_for, controls  # noqa: F401 (fixture)

AGENT = "algo:agent_desk"
BUY = {"symbol": "AAPL", "action": "BUY", "quantity": 1}
SELL = {"symbol": "AAPL", "action": "SELL", "quantity": 1}
STOCK_ROUTES = {
    "/orders/market": BUY,
    "/orders/limit": BUY | {"limit_price": 100},
    "/orders/bracket": BUY | {"limit_price": 100, "stop_loss_price": 90},
    "/orders/stop": SELL | {"stop_price": 90},
    "/orders/trailing-stop": SELL | {"trailing_percent": 5},
    "/orders/on-close": SELL,
    "/orders/quick": {"symbol": "AAPL", "action": "BUY"},
    "/positions/close/AAPL": None,
    "/positions/close-all": None,
}
OPTION_ROUTES = {  # tested on the service below: a preview needs quotes the stock fake has none of
    "/options/order",
    "/options/strategy",
    "/options/positions/close/{con_id}",
}
SENDS_NO_ORDER = {
    "/orders/cancel-all",
    "/orders/cancel/{order_id}",
    "/options/strategy/preview",
    "/options/order/preview",
    "/watchlist/reload",
    "/algos/{key}/start",
    "/algos/{key}/stop",
    "/allocator/settings",
    "/news/tone",
    "/news/second-look",
    "/backtests/run",
    "/backtests/{run_id}",
    "/backtests/{run_id}/stop",
}
NOT_PAPER = {"live": ["U1234567"], "live beside paper": ["DU1", "U1234567"], "none reported": []}


def send(path, owner):
    body = STOCK_ROUTES[path]
    return api_request(
        "POST", path, headers={"X-Order-Ref": owner}, **({"json": body} if body else {})
    )


@pytest.fixture
def account(broker):  # noqa: F811
    """``account(accounts)``: 10 AAPL held with our stop on them, TWS logged in to ``accounts``."""

    def install(accounts):
        ib = broker([_pos(AAPL, 10)])
        ib.client.getReqId = iter(range(1, 99)).__next__
        ib.resting = [FakeTrade(AAPL, _order(5, 1))]
        ib.managedAccounts = lambda: accounts
        return ib

    return install


@pytest.mark.parametrize("accounts", NOT_PAPER.values(), ids=NOT_PAPER)
@pytest.mark.parametrize("path", STOCK_ROUTES)
def test_an_agents_order_is_refused_off_paper(account, path, accounts):
    """Nothing is sent, and the stop a close would replace keeps working."""
    ib = account(accounts)
    r = send(path, AGENT)
    assert (r.status_code, r.json()["success"]) == (403, False)
    assert "paper accounts only" in r.json()["detail"]
    assert ib.placed == [] and ib.cancelled == []
    assert "U1234567" not in r.text  # no account number in the answer


@pytest.mark.parametrize("path", STOCK_ROUTES)
def test_an_agents_order_goes_out_on_paper(account, path):
    ib = account(["DU1", "DU2"])
    r = send(path, AGENT)
    assert r.status_code == 200, r.text
    assert ib.placed and all(o.orderRef == AGENT for _, o in ib.placed)


@pytest.mark.parametrize("owner", ["algo:orb", "manual:dashboard", ""])
@pytest.mark.parametrize("path", STOCK_ROUTES)
def test_other_orders_are_not_affected_on_a_live_account(account, path, owner):
    ib = account(["U1234567"])
    assert send(path, owner).status_code == 200
    assert ib.placed


def test_no_agent_is_cleared_for_live():
    """Letting an agent trade real money is a decision of its own: change this test with it."""
    assert frozenset() == order_tags.LIVE_AGENTS


@pytest.mark.parametrize("path", STOCK_ROUTES)
def test_clearing_one_agent_for_live_clears_no_other(account, monkeypatch, path):
    """How an agent goes live one day, alone or beside its paper twin (another key)."""
    monkeypatch.setattr(order_tags, "LIVE_AGENTS", frozenset({"agent_desk_live"}))
    ib = account(["U1234567"])
    assert send(path, AGENT).status_code == 403 and ib.placed == []
    assert send(path, "algo:agent_desk_live").status_code == 200 and ib.placed


@pytest.mark.parametrize("accounts", NOT_PAPER.values(), ids=NOT_PAPER)
def test_an_agents_option_orders_are_refused_off_paper(opt_ib, accounts):  # noqa: F811
    opt_ib.managedAccounts = lambda: accounts
    expiry = opt_ib.chain["expirations"][1]
    call = asyncio.run(contracts.options("XYZ", [(expiry, 100.0, "C")]))[0]
    opt_ib.held = [(call, 2)]
    leg = {"expiry": expiry, "strike": 100.0, "right": "C", "action": "SELL", "ratio": 1}

    async def as_agent(work):
        ORDER_REF.set(AGENT)
        return await work

    for work in (
        option_service.place_legs_order("XYZ", [leg]),
        option_service.place_strategy("XYZ", "bull_put_spread"),
        option_service.close_position(call.conId),
    ):
        with pytest.raises(PaperOnlyError):
            asyncio.run(as_agent(work))
    assert opt_ib.placed == []


def test_every_state_changing_route_is_sorted_into_order_or_no_order():
    """A new route that sends orders has to be added to the tests above."""
    import main

    changing = {
        path for path, ops in main.app.openapi()["paths"].items() if set(ops) - {"get", "head"}
    }
    tested = {
        "/positions/close/{symbol}" if p == "/positions/close/AAPL" else p for p in STOCK_ROUTES
    }
    assert changing == tested | OPTION_ROUTES | SENDS_NO_ORDER


def test_every_function_that_sends_an_order_asks_order_ib_first():
    """The lock covers what passes ``order_ib``. A function that is handed ``ib`` got it from a
    caller that did (``_send_quick``); ``arrivals.place`` is the wrapper around ``placeOrder``."""
    app = paths.BACKEND / "app"
    senders = {}
    for file in app.rglob("*.py"):
        for fn in ast.walk(ast.parse(file.read_text())):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            calls = {ast.unparse(c.func) for c in ast.walk(fn) if isinstance(c, ast.Call)}
            if any(c.endswith(".placeOrder") or c == "arrivals.place" for c in calls):
                handed = "ib" in {a.arg for a in fn.args.args}
                senders[f"{file.stem}.{fn.name}"] = handed or "ib_connection.order_ib" in calls
    assert len(senders) >= 12, senders  # the search still finds them
    assert [name for name, guarded in senders.items() if not guarded] == []
    assert {n for n in senders if n.startswith("arrivals.")} == {"arrivals.place"}


@pytest.mark.parametrize(
    "ref, only",
    [(AGENT, True), ("algo:agent_other", True), ("agent_desk", True)]
    + [(r, False) for r in ("algo:orb", "manual:dashboard", "manual:mcp", "algo:", "", None)],
)
def test_which_tags_are_agents(ref, only):
    assert paper_only(ref) is only


@pytest.fixture
def agent_algo(controls, monkeypatch):  # noqa: F811
    """The real AlgoService with an agent registered whose script is the fake algo."""
    service, marks, _ = controls
    entry = {
        "key": "agent_test",
        "title": "Test Agent",
        "script": "opening_range_breakout_algo.py",
        "sessions": ["RTH"],
    }
    monkeypatch.setitem(algo_module._BY_KEY, "agent_test", entry)
    return service, marks


@pytest.mark.parametrize("mode", ["live_trading", None])
def test_start_refuses_an_agent_off_paper(agent_algo, monkeypatch, mode):
    service, marks = agent_algo
    monkeypatch.setattr(ib_connection, "mode", mode)
    r = api_request("POST", "/algos/agent_test/start")
    assert r.status_code == 403 and "paper account only" in r.json()["detail"]
    assert service._procs == {} and marks() == []


def test_start_runs_an_agent_cleared_for_live_on_a_live_account(agent_algo, monkeypatch):
    _, marks = agent_algo
    monkeypatch.setattr(ib_connection, "mode", "live_trading")
    monkeypatch.setattr(order_tags, "LIVE_AGENTS", frozenset({"agent_test"}))
    assert api_request("POST", "/algos/agent_test/start").status_code == 200
    assert _wait_for(lambda: marks().count("running") == 1)


def test_start_runs_an_agent_on_paper_and_other_algos_anywhere(agent_algo, monkeypatch):
    _, marks = agent_algo
    monkeypatch.setattr(ib_connection, "mode", "paper_trading")
    assert api_request("POST", "/algos/agent_test/start").status_code == 200
    assert _wait_for(lambda: marks().count("running") == 1)
    monkeypatch.setattr(ib_connection, "mode", "live_trading")
    assert api_request("POST", "/algos/orb/start").status_code == 200
    assert _wait_for(lambda: marks().count("running") == 2)
