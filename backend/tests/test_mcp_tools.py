"""What each tool of the MCP server hands to the services: the orders a Claude app sends from a phone. Every value
must arrive under its own name (a stop price passed as a limit would be a wrong order), tagged as placed by
hand through MCP; and no tool may be missing here."""

import asyncio
import inspect
import json
import re
from pathlib import Path

import pytest

import mcp_server as server
from app.core.order_tags import ORDER_REF

LEG = {"expiry": "20270115", "strike": 200.0, "right": "C", "action": "BUY", "ratio": 1}
# tool: (what the app sends, service, method, what must arrive)
TOOLS = {
    "get_account_profile": ({}, "account_service", "get_account_summary", {}),
    "get_portfolio": ({}, "account_service", "get_portfolio", {}),
    "get_pnl": ({}, "account_service", "get_pnl", {}),
    "get_positions": ({}, "position_service", "get_positions", {}),
    "close_position": ({"symbol": "aapl"}, "position_service", "close_position", {"symbol": "AAPL"}),
    "close_all_positions": ({}, "position_service", "close_all_positions", {}),
    "get_stock_price": ({"symbol": "aapl"}, "market_service", "get_price", {"symbol": "AAPL"}),
    "get_quote": ({"symbol": "aapl"}, "market_service", "get_quote", {"symbol": "AAPL"}),
    "get_fundamentals": (
        {"symbol": "aapl", "as_of": "2026-06-30", "quarters": 99}, "fundamentals_service", "get",
        {"symbol": "AAPL", "as_of": "2026-06-30", "quarters": 40},
    ),
    "place_market_order": (
        {"symbol": "aapl", "action": "buy", "quantity": 3}, "order_service", "place_market_order",
        {"symbol": "AAPL", "action": "BUY", "quantity": 3},
    ),
    "place_limit_order": (
        {"symbol": "aapl", "action": "sell", "quantity": 3, "limit_price": 201.5, "outside_rth": True, "tif": "GTC"},
        "order_service", "place_limit_order",
        {"symbol": "AAPL", "action": "SELL", "quantity": 3, "limit_price": 201.5, "outside_rth": True, "tif": "GTC"},
    ),
    "place_stop_order": (
        {"symbol": "aapl", "action": "sell", "quantity": 3, "stop_price": 190.5, "tif": "GTC"}, "order_service", "place_stop_order",
        {"symbol": "AAPL", "action": "SELL", "quantity": 3, "stop_price": 190.5, "tif": "GTC"},
    ),
    "place_trailing_stop_order": (
        {"symbol": "aapl", "action": "sell", "quantity": 3, "trailing_percent": 2.5, "tif": "GTC"},
        "order_service", "place_trailing_stop_order",
        {"symbol": "AAPL", "action": "SELL", "quantity": 3, "trailing_percent": 2.5, "tif": "GTC"},
    ),
    "place_bracket_order": (
        {"symbol": "aapl", "action": "buy", "quantity": 3, "limit_price": 200, "stop_loss_price": 195, "take_profit_price": 210, "tif": "GTC"},
        "order_service", "place_bracket_order",
        {"symbol": "AAPL", "action": "BUY", "quantity": 3, "limit_price": 200, "stop_loss_price": 195, "take_profit_price": 210, "tif": "GTC"},
    ),
    "place_quick_order": ({"symbol": "aapl", "action": "buy"}, "order_service", "place_quick_order", {"symbol": "AAPL", "action": "BUY"}),
    "get_open_orders": ({}, "order_service", "get_open_orders", {}),
    "get_order_status": ({"order_id": 41}, "order_service", "get_order", {"order_id": 41}),
    "get_executions": ({}, "order_service", "get_executions", {}),
    "cancel_order": ({"order_id": 41}, "order_service", "cancel_order", {"order_id": 41}),
    "cancel_all_orders": ({}, "order_service", "cancel_all_orders", {}),
    "list_watchlists": ({}, "watchlist_service", "list_watchlist_names", {}),
    "get_watchlist": ({"name": "rsi"}, "watchlist_service", "get_watchlist", {"name": "rsi"}),
    "get_top_trade_rate": ({"limit": 99}, "watchlist_service", "get_top_trade_rate", {"limit": 50}),
    "list_option_strategies": ({}, "option_service", "catalog", {}),
    "analyze_option_regime": ({"symbol": "spy"}, "option_service", "get_regime", {"symbol": "SPY"}),
    "get_option_chain": ({"symbol": "spy"}, "option_service", "get_chain", {"symbol": "SPY"}),
    "get_option_quotes": (
        {"symbol": "spy", "expiry": "20270115", "right": "p", "strikes": [690.0], "around": 99}, "option_service", "get_quotes",
        {"symbol": "SPY", "expiry": "20270115", "right": "P", "strikes": [690.0], "around": 15},
    ),
    "preview_option_strategy": (
        {"symbol": "spy", "strategy": "iron_condor", "quantity": 2, "dte": 30, "expiry": "20270115", "back_expiry": "20270219", "max_risk": 500},
        "option_service", "build_strategy",
        {"symbol": "SPY", "strategy": "iron_condor", "quantity": 2, "dte": 30, "expiry": "20270115", "back_expiry": "20270219", "max_risk": 500},
    ),
    "place_option_strategy": (
        {"symbol": "spy", "strategy": "iron_condor", "quantity": 2, "dte": 30, "expiry": "20270115", "back_expiry": "20270219",
         "price_mode": "natural", "limit_price": -1.25, "tif": "GTC", "max_risk": 500},
        "option_service", "place_strategy",
        {"symbol": "SPY", "strategy": "iron_condor", "quantity": 2, "dte": 30, "expiry": "20270115", "back_expiry": "20270219",
         "price_mode": "natural", "limit_price": -1.25, "tif": "GTC", "max_risk": 500},
    ),
    "preview_option_order": (
        {"symbol": "spy", "legs": [LEG], "quantity": 2}, "option_service", "price_legs", {"symbol": "SPY", "legs": [LEG], "quantity": 2},
    ),
    "place_option_order": (
        {"symbol": "spy", "legs": [LEG], "quantity": 2, "price_mode": "natural", "limit_price": 3.1, "tif": "GTC", "allow_undefined_risk": True},
        "option_service", "place_legs_order",
        {"symbol": "SPY", "legs": [LEG], "quantity": 2, "price_mode": "natural", "limit_price": 3.1, "tif": "GTC", "allow_undefined_risk": True},
    ),
    "get_option_positions": ({}, "option_service", "get_positions", {}),
    "close_option_position": (
        {"con_id": 7001, "price_mode": "mid", "limit_price": 5.4}, "option_service", "close_position",
        {"con_id": 7001, "price_mode": "mid", "limit_price": 5.4},
    ),
}  # fmt: skip
ELSEWHERE = {"connect", "get_status"}  # below, and tests/test_ownership.py


def call(tool, args):
    return asyncio.run(getattr(server, tool)(**args))


@pytest.fixture
def arrives(monkeypatch):
    """Replaces one service method by a stand-in with its signature; what it was called with, by name."""

    def replace(service, method, answer=None):
        service, got = getattr(server, service), {}
        real = getattr(service, method)
        signature = inspect.signature(real)

        def stand_in(*args, **kwargs):
            got["args"] = dict(signature.bind(*args, **kwargs).arguments)
            got["ref"] = ORDER_REF.get()
            if isinstance(answer, Exception):
                raise answer
            return answer

        async def later(*args, **kwargs):
            return stand_in(*args, **kwargs)

        monkeypatch.setattr(
            service, method, later if inspect.iscoroutinefunction(real) else stand_in
        )
        return got

    return replace


def test_no_tool_is_missing_here():
    assert {t.name for t in asyncio.run(server.mcp.list_tools())} == set(TOOLS) | ELSEWHERE


def test_each_tool_says_whether_it_only_reads_or_trades():
    """Judged by the service method behind it, not by the tool's own name. Claude's apps ask before a tool that
    trades; one that says nothing may count as harmless."""
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    says = {
        n: (t.annotations.read_only_hint, t.annotations.destructive_hint) for n, t in tools.items()
    }
    sends = {
        n
        for n, (_, _, method, _) in TOOLS.items()
        if method.startswith(("place_", "close_", "cancel_"))
    }
    assert len(sends) == 13
    want = {n: (n not in sends, n in sends) for n in TOOLS}
    assert says == want | {"get_status": (True, False), "connect": (False, False)}
    titles = [t.title for t in tools.values()]
    assert all(titles) and len(set(titles)) == len(titles)


def test_the_page_about_the_server_names_each_tool_and_no_other():
    page = (Path(__file__).resolve().parents[2] / "docs/mcp-server.md").read_text()
    table = page[page.index("## What Claude can do with it") : page.index("Ask in plain words")]
    named = re.findall(r"`([a-z_]+)`", table)
    assert sorted(named) == sorted(set(TOOLS) | ELSEWHERE)


@pytest.mark.parametrize("tool", TOOLS)
def test_what_a_tool_hands_over(arrives, tool):
    args, service, method, want = TOOLS[tool]
    got = arrives(service, method, ({"ok": 1}, []) if method == "price_legs" else {"ok": 1})
    answer = json.loads(call(tool, args))
    assert got["args"] == want and got["ref"] == "manual:mcp"
    assert '"ok": 1' in json.dumps(answer)  # and the service's answer comes back
    assert ORDER_REF.get() != "manual:mcp"  # the tag ends with the call


@pytest.mark.parametrize(
    ("tool", "args", "why"),
    [
        ("place_market_order", {"symbol": "AAPL", "action": "buy", "quantity": 0}, "quantity"),
        ("place_limit_order", {"symbol": "AAPL", "action": "hold", "quantity": 1, "limit_price": 5}, "action"),
        ("place_stop_order", {"symbol": "", "action": "sell", "quantity": 1, "stop_price": 5}, "symbol"),
        ("place_bracket_order", {"symbol": "AAPL", "action": "buy", "quantity": 1, "limit_price": 200, "stop_loss_price": 205}, "stop"),
        ("close_position", {"symbol": " "}, "input"),
        ("place_option_order", {"symbol": "SPY", "legs": []}, "legs"),
        ("get_option_quotes", {"symbol": "SPY", "right": "x"}, "right must be C, P or both"),
    ],
)  # fmt: skip
def test_a_bad_input_is_an_answer_and_reaches_nothing(arrives, tool, args, why):
    _, service, method, _ = TOOLS[tool]
    got = arrives(service, method)
    answer = call(tool, args)
    assert answer.startswith("Error: ") and why in answer and got == {}


def test_a_refusal_comes_back_as_its_reason(arrives):
    from app.core.errors import BadRequestError

    arrives("order_service", "place_market_order", BadRequestError("Order rejected: no margin"))
    answer = call("place_market_order", {"symbol": "AAPL", "action": "buy", "quantity": 1})
    assert answer == "Error: Order rejected: no margin"


@pytest.mark.parametrize("up", [True, False])
def test_connect_says_whether_it_worked(monkeypatch, up):
    class IB:
        def isConnected(self):
            return up

    async def connect():
        return IB()

    monkeypatch.setattr(server.ib_connection, "connect", connect)
    monkeypatch.setattr(server.ib_connection, "mode", "paper_trading" if up else None)
    assert (json.loads(call("connect", {}))["status"] == "connected") is up


def test_the_server_connects_when_it_starts_and_leaves_when_it_stops(monkeypatch, capsys):
    seen = []

    async def note(what):
        seen.append(what)

    monkeypatch.setattr(server.ib_connection, "start", lambda: note("start"))
    monkeypatch.setattr(server.ib_connection, "disconnect", lambda: note("disconnect"))

    async def run():
        async with server.server_lifespan(server.mcp):
            seen.append("serving")

    asyncio.run(run())
    assert seen == ["start", "serving", "disconnect"]
    assert capsys.readouterr().out == ""  # stdout is the protocol's: a print there breaks it
