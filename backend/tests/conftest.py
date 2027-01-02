"""Shared fixtures: a mocked backend REST API for exercising the algos.

The algos are HTTP clients of the FastAPI backend, so the whole strategy
surface can be tested without IBKR by swapping the ``BackendClient``'s httpx
client for one backed by ``httpx.MockTransport``. ``MockBroker`` simulates
just enough broker state (positions, orders, quotes, history) for the
strategies' order flows to round-trip.
"""

import json
import os
import re
import sys
import time
from types import SimpleNamespace

# The in-process API tests call the app as http://test (main.ALLOWED_HOSTS is read at import).
os.environ.setdefault("API_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1],.ts.net,test")
# The shipped algos are tested as shipped, whatever private ones this checkout has; scripts/private_check.sh,
# which borrows these fixtures for the private tests, names their folder.
os.environ["PRIVATE_ALGOS"] = os.environ.get("TEST_PRIVATE_ALGOS", "")
os.environ["NEWS_FEED"] = "0"  # no test asks the real SEC, or loads FinBERT, in the background

import httpx
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND_DIR)  # app.*, main
sys.path.insert(0, os.path.join(BACKEND_DIR, "algo"))  # algo modules


class MockBroker:
    """In-memory stand-in for the backend REST API.

    Marketable limits fill fully at the limit price (set ``fill_all = False``
    to simulate unfilled orders). Fills update ``positions`` so the algos'
    reconcile-from-positions logic is exercised for real.
    """

    def __init__(self):
        self.positions = {}  # symbol -> position dict
        self.orders = []  # placed order payloads, annotated with _kind
        self.cancelled = []  # order ids
        self.next_id = 100
        self.history = {}  # symbol -> list of bar dicts
        self.quotes = {}  # symbol -> quote dict
        self.depth = {}  # symbol -> {"bids": [...], "asks": [...]}
        self.news = {}  # symbol -> list of headline dicts, newest first
        self.fill_all = True
        self.fill_qty = None  # set to simulate a partial fill of every limit/entry
        self.fill_on_cancel = 0  # shares of a limit that fill while its cancel is in flight
        self.dead_stops = False  # attached stops come back rejected
        self.status = {}  # orderId -> broker status
        self.cancel_ends = {}  # orderId -> (status, filled) a cancelled order reports instead of Cancelled
        self.contracts = {}  # symbol -> /market/contract data (default: COMMON stock)
        self.executions = []  # /orders/executions rows
        self.open_orders = []  # /orders/open rows
        self.open_orders_fail = 0  # this many /orders/open reads answer 500 first
        self.report_oca = True  # TWS echoes (and renames) bracket OCA groups
        self.flow = {}  # symbol -> /market/flow data (absent: endpoint fails)
        self.rvol = {}  # symbol -> rvol value (absent: endpoint fails)
        self.data_live = True  # /health market_data.live
        self.mode = None  # /health mode (paper_trading | live_trading); None: not reported
        self.requests = []  # every request received (headers, paths)
        self.closes = []  # (symbol, shares asked for or None = all) of each accepted close
        self.close_row = {}  # fields of its answer that differ
        self.close_status = {}  # symbol -> HTTP status /positions/close/{symbol} answers instead
        self.close_fills = (
            True  # False: a close is accepted but rests (after hours) and the position stays
        )
        self.positions_fail = False  # /positions/ answers 500
        self.sizes = {}  # algo key -> what the allocator answers (absent: 404)
        self.ssr = {}  # symbol -> /market/ssr restricted (True / False / None); absent: 404
        self.on_close_status = {}  # symbol -> status /orders/on-close answers (PreSubmitted)
        # symbol -> execution rows a close of it produces; like IB's they arrive late: the first
        # /orders/executions read after the close doesn't have them yet, the next one does
        self.close_execs = {}
        self._late_execs = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path

        def ok(data):
            return httpx.Response(200, json={"success": True, "data": data})

        if path.startswith("/market/quote/"):
            quote = self.quotes.get(path.rsplit("/", 1)[1])
            return ok(quote) if quote else httpx.Response(500)
        if path.startswith("/market/ssr/"):
            sym = path.rsplit("/", 1)[1]
            if sym not in self.ssr:
                return httpx.Response(404)
            return ok({"symbol": sym, "restricted": self.ssr[sym]})
        if path.startswith("/allocator/size/"):
            size = self.sizes.get(path.rsplit("/", 1)[1])
            return ok({"size": size, "why": "test"}) if size is not None else httpx.Response(404)
        if path.startswith("/market/price/"):
            sym = path.rsplit("/", 1)[1]
            return ok({"symbol": sym, "price": self.quotes.get(sym, {}).get("last")})
        if path.startswith("/market/depth/"):
            sym = path.rsplit("/", 1)[1]
            book = self.depth.get(sym)
            return ok({"symbol": sym, **book}) if book else httpx.Response(500)
        if path == "/health":
            body = {"status": "healthy", "market_data": {"live": self.data_live}}
            if self.mode:
                body["mode"] = self.mode
            return httpx.Response(200, json=body)
        if path.startswith("/market/flow/"):
            data = self.flow.get(path.rsplit("/", 1)[1])
            return ok(data) if data else httpx.Response(500)
        if path.startswith("/market/rvol/"):
            sym = path.rsplit("/", 1)[1]
            return (
                ok({"symbol": sym, "rvol": self.rvol[sym]})
                if sym in self.rvol
                else httpx.Response(500)
            )
        if path.startswith("/market/contract/"):
            sym = path.rsplit("/", 1)[1]
            return ok(self.contracts.get(sym, {"symbol": sym, "stockType": "COMMON"}))
        if path == "/orders/executions":
            answer = list(self.executions)
            self.executions += self._late_execs
            self._late_execs = []
            return ok(answer)
        if path.startswith("/market/history/"):
            return ok(self.history.get(path.rsplit("/", 1)[1], []))
        if path.startswith("/news/headlines/"):
            return ok(self.news.get(path.rsplit("/", 1)[1], []))
        if path == "/positions/" and self.positions_fail:
            return httpx.Response(500, json={"detail": "down"})
        if path == "/positions/":
            return ok(list(self.positions.values()))
        if path.startswith("/positions/close/"):
            sym = path.rsplit("/", 1)[1]
            if sym in self.close_status:
                return httpx.Response(self.close_status[sym], json={"detail": "refused"})
            shares = json.loads(request.content or b"null")
            self.closes.append((sym, (shares or {}).get("shares")))
            pos = self.positions.get(sym)
            if self.close_fills and pos:
                pos["position"] -= (shares or {}).get("shares") or pos["position"]
                if not pos["position"]:
                    self.positions.pop(sym)
            self._late_execs += self.close_execs.pop(sym, [])
            row = {"closed": sym, "status": "Filled" if self.close_fills else "Submitted"}
            return ok(row | self.close_row)
        if path == "/positions/close-all":
            self.positions.clear()
            return ok({"closed": "all"})
        if path.startswith("/orders/cancel/"):
            oid = int(path.rsplit("/", 1)[1])
            self.cancelled.append(oid)
            order = next((o for o in self.orders if o["orderId"] == oid), None)
            if order and order["_kind"] == "limit" and self.fill_on_cancel:
                late = min(self.fill_on_cancel, order["quantity"] - order.get("_filled", 0))
                if late > 0:
                    order["_filled"] = order.get("_filled", 0) + late
                    self._apply_fill(order, late)
            return ok({"cancelled": True})
        if path == "/orders/open":
            if self.open_orders_fail:
                self.open_orders_fail -= 1
                return httpx.Response(500, json={"success": False, "detail": "TWS busy"})
            return ok(self.open_orders)
        if request.method == "GET" and re.fullmatch(r"/orders/\d+", path):
            oid = int(path.rsplit("/", 1)[1])
            order = next((o for o in self.orders if o["orderId"] == oid), None)
            if order is None:
                return httpx.Response(404)
            status = "Cancelled" if oid in self.cancelled else self.status.get(oid, "Submitted")
            filled = order.get("_filled", 0)
            if oid in self.cancelled and oid in self.cancel_ends:
                status, filled = self.cancel_ends[oid]
            return ok(
                {
                    "orderId": oid,
                    "status": status,
                    "ocaGroup": order.get("_oca_group") or order.get("oca_group"),
                    "filled": filled,
                    "avgFillPrice": order.get("limit_price", 0.0),
                }
            )
        if path == "/orders/bracket":
            # Recorded as a "limit" parent + attached opposite "stop" child so
            # assertions read the same as the old limit-then-stop flow.
            payload = json.loads(request.content or b"{}")
            filled = (
                self.fill_qty
                if self.fill_qty is not None
                else payload["quantity"]
                if self.fill_all
                else 0
            )
            self.next_id += 1
            parent = {**payload, "_kind": "limit", "orderId": self.next_id, "_filled": filled}
            exit_action = "SELL" if payload["action"] == "BUY" else "BUY"
            self.next_id += 1
            stop = {
                "symbol": payload["symbol"],
                "action": exit_action,
                "quantity": payload["quantity"],
                "stop_price": payload["stop_loss_price"],
                "_kind": "stop",
                "orderId": self.next_id,
                "parentId": parent["orderId"],
                **{k: v for k, v in payload.items() if k.startswith("stop_adjust_")},
            }
            if payload.get("oca_type") and self.report_oca:
                stop["_oca_group"] = f"TWS{parent['orderId']}"  # TWS renames the group
            self.orders += [parent, stop]
            take_profit = None
            if payload.get("take_profit_price"):
                self.next_id += 1
                take_profit = {
                    "symbol": payload["symbol"],
                    "action": exit_action,
                    "quantity": payload["quantity"],  # TWS sizes children to the parent
                    "limit_price": payload["take_profit_price"],
                    "_kind": "limit",
                    "orderId": self.next_id,
                    "parentId": parent["orderId"],
                }
                self.orders.append(take_profit)
            if self.dead_stops:
                self.status[stop["orderId"]] = "Inactive"
            if filled:
                self._apply_fill(payload, filled)
            return ok(
                {
                    "parent": {
                        "orderId": parent["orderId"],
                        "filled": filled,
                        "avgFillPrice": payload["limit_price"],
                        "status": "Filled" if filled == payload["quantity"] else "Submitted",
                    },
                    "takeProfit": {"orderId": take_profit["orderId"]} if take_profit else None,
                    "stopLoss": {"orderId": stop["orderId"], "status": "PreSubmitted"},
                }
            )
        if path == "/orders/on-close":
            # MOC / LOC: rests until the closing auction (tests empty ``positions`` to fill it).
            payload = json.loads(request.content or b"{}")
            self.next_id += 1
            payload |= {"_kind": "on-close", "orderId": self.next_id}
            self.orders.append(payload)
            status = self.on_close_status.get(payload["symbol"], "PreSubmitted")
            self.status[self.next_id] = status
            return ok({"orderId": self.next_id, "status": status, "filled": 0})
        if path in ("/orders/limit", "/orders/stop", "/orders/trailing-stop"):
            payload = json.loads(request.content or b"{}")
            self.next_id += 1
            payload["_kind"] = path.rsplit("/", 1)[1]
            payload["orderId"] = self.next_id
            self.orders.append(payload)
            if path == "/orders/limit" and payload.get("wait_fill") is False:
                # Resting order (e.g. a take-profit): fills later, if ever.
                return ok({"orderId": self.next_id, "filled": 0, "status": "Submitted"})
            if path == "/orders/limit":
                filled = (
                    min(self.fill_qty, payload["quantity"])
                    if self.fill_qty is not None
                    else payload["quantity"]
                    if self.fill_all
                    else 0
                )
                payload["_filled"] = filled
                if filled:
                    self._apply_fill(payload, filled)
                return ok(
                    {
                        "orderId": self.next_id,
                        "filled": filled,
                        "avgFillPrice": payload["limit_price"],
                        "status": "Filled" if filled else "Submitted",
                    }
                )
            return ok({"orderId": self.next_id, "status": "Submitted"})
        return httpx.Response(404)

    def _apply_fill(self, payload, filled):
        sym = payload["symbol"]
        pos = self.positions.get(
            sym,
            {
                "symbol": sym,
                "position": 0,
                "avgCost": 0.0,
                "marketPrice": payload["limit_price"],
            },
        )
        pos["position"] += filled if payload["action"] == "BUY" else -filled
        pos["avgCost"] = payload["limit_price"]
        if pos["position"] == 0:
            self.positions.pop(sym, None)
        else:
            self.positions[sym] = pos

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler), base_url="http://mock"
        )

    def orders_of(self, kind: str, action: str | None = None) -> list:
        """Placed orders filtered by kind (limit/stop/trailing-stop) and action."""
        return [
            o
            for o in self.orders
            if o["_kind"] == kind and (action is None or o.get("action") == action)
        ]


@pytest.fixture(autouse=True)
def fixed_pricing(monkeypatch):
    """Tests assume IBKR Pro Fixed unless they name a plan, whatever IB_PRICING the machine has."""
    from app.core.orders import costs

    monkeypatch.setattr(costs, "PLAN", "fixed")
    monkeypatch.setenv("IB_PRICING", "fixed")  # backtest worker processes import costs afresh


@pytest.fixture(autouse=True)
def no_run_log_files(monkeypatch):
    """Keep tests from creating per-run log files under backend/algo/logs/."""
    from utils import run_logger

    monkeypatch.setattr(run_logger, "write_line", lambda prefix, line: None)
    monkeypatch.setattr(run_logger, "append_journal", lambda prefix, row: None)
    monkeypatch.setattr(run_logger, "append_csv", lambda name, row: None)


@pytest.fixture(autouse=True)
def isolated_news_feed(tmp_path, monkeypatch):
    """The news feed records to a per-test folder, and starts empty."""
    from app.core.company import news_feed
    from app.services.company.news_feed_service import news_feed_service

    monkeypatch.setattr(news_feed, "DIR", tmp_path / "news_feed")
    news_feed.feed.clear()
    news_feed_service.__init__()


@pytest.fixture(autouse=True)
def isolated_arrivals(tmp_path, monkeypatch):
    """Arrival quotes go to a per-test folder, never backend/backtest/data/arrivals."""
    from app.core.orders import arrivals

    monkeypatch.setattr(arrivals, "DIR", tmp_path / "arrivals")
    arrivals.clear()
    yield
    arrivals.clear()


@pytest.fixture(autouse=True)
def isolated_stop_fills(tmp_path, monkeypatch):
    """Stop fills go to a per-test folder, never backend/backtest/data/stopfills."""
    from app.core.orders import stop_fills

    monkeypatch.setattr(stop_fills, "DIR", tmp_path / "stopfills")
    stop_fills.clear()
    yield
    stop_fills.clear()


@pytest.fixture(autouse=True)
def isolated_conn_events(tmp_path, monkeypatch):
    """The IB connection history goes to a per-test folder, never backend/backtest/data/ib_events."""
    from app.core.ib import conn_events

    monkeypatch.setattr(conn_events, "DIR", tmp_path / "ib_events")
    yield
    conn_events.enable(False)


@pytest.fixture(autouse=True)
def isolated_allocator(tmp_path, monkeypatch):
    """The allocator's settings and recorded sizes are kept in a per-test folder."""
    from app.services.algos.allocator_service import allocator_service

    monkeypatch.setattr(allocator_service, "folder", tmp_path / "allocator")
    monkeypatch.setattr(allocator_service, "executions", str(tmp_path / "executions"))
    monkeypatch.setattr(allocator_service, "_state", None)
    monkeypatch.setattr(allocator_service, "_results", None)


@pytest.fixture(autouse=True)
def isolated_day_loss(tmp_path, monkeypatch):
    """The day the account passed its loss limit is kept in a per-test folder, never logs/."""
    from app.core.orders import day_loss

    monkeypatch.setattr(day_loss, "PATH", tmp_path / "day_loss.json")


@pytest.fixture(autouse=True)
def isolated_ownership_ledgers(tmp_path, monkeypatch):
    """Algos' ownership ledgers (logs/<key>.owned.json) live in a per-test
    temp dir: a test's fake fills must never be adopted by a real algo."""
    from utils import run_logger

    monkeypatch.setattr(run_logger, "LOG_DIR", str(tmp_path / "algo-logs"))


@pytest.fixture(autouse=True)
def no_fill_wait(monkeypatch):
    """Tests without executions shouldn't sit through the wait for a close's fills."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "FILL_WAIT_SECONDS", 0.0)
    from utils import fills

    monkeypatch.setattr(fills, "EXIT_FILL_PAUSE", 0.0)  # the reads still happen, without the sleep
    from app.services.orders import order_verdict

    monkeypatch.setattr(order_verdict, "VERDICT_TIMEOUT", 0.0)  # fake orders stay "Submitted"


@pytest.fixture(autouse=True)
def plain_entry_filters(monkeypatch):
    """Top trade rate's new-lean filter and symbol ranking are off unless a
    test turns them on: most tests use a book that leans from the first read
    and the plain rotation through the scanner."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "FRESH_LEAN_BELOW", 0.0)
    monkeypatch.setattr(tt, "RANK_DEPTH", False)


@pytest.fixture
def scale_out(monkeypatch):
    """Top trade rate with the mini-profit scale-out switched on (the default
    is off): bank half at +0.5x stop, runner on a 0.66x-stop trail. Tests of
    the take-profit / scale-out mechanics use these numbers."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "SCALE_OUT_FRACTION", 0.5)
    monkeypatch.setattr(tt, "TRAIL_TIERS", [(1.0, 0.66), (2.0, 1.0), (3.3, 1.33), (5.3, 2.0)])


@pytest.fixture
def broker():
    return MockBroker()


def bars_for(day: str, specs) -> list[dict]:
    """Build 1-min bar dicts from (hour, minute, open, high, low, close, volume)."""
    return [
        {
            "date": f"{day} {h:02d}:{m:02d}:00-04:00",
            "open": o,
            "high": hi,
            "low": lo,
            "close": c,
            "volume": v,
        }
        for (h, m, o, hi, lo, c, v) in specs
    ]


def api_request(method: str, path: str, **kwargs) -> httpx.Response:
    """One request against the real FastAPI app over an in-process ASGI transport."""
    import asyncio

    import main

    async def run():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(run())


@pytest.fixture(autouse=True)
def ib_servers_up(monkeypatch):
    """Fake IB sessions are linked to IB's servers unless a test says otherwise
    (new orders are refused while they aren't)."""
    from app.core.ib.ib_connection import ib_connection

    monkeypatch.setattr(ib_connection, "server_connected", True)


@pytest.fixture(autouse=True)
def no_fetch_retry_pause(monkeypatch):
    """The fetcher asks an empty history page again after a pause; tests
    don't wait for it."""
    from backtest.sources import fetch

    monkeypatch.setattr(fetch, "RETRY_PAUSE", 0.0)


# TEST_CLOCK_SHIFT_DAYS=N runs every test with the process clock (app/core/clock.py: now_ny, the
# session calendar, the algos' clocks) N days ahead, so a dated switch in the code (e.g. routing's
# 2026-12-06 overnight venue change) fails a test before the day it reaches every CI run.
CLOCK_SHIFT_DAYS = float(os.environ.get("TEST_CLOCK_SHIFT_DAYS") or 0)


def clock_ahead(monkeypatch, days):
    """The process clock ``days`` ahead. Not through ``clock.use``: that is a backtest's simulated time,
    in which the agents' model calls block instead of being awaited."""
    from app.core import clock

    ahead = SimpleNamespace(time=lambda: time.time() + days * 86400, monotonic=time.monotonic)
    monkeypatch.setattr(clock, "_time", ahead)


@pytest.fixture(autouse=True)
def _clock_shift(monkeypatch):
    if CLOCK_SHIFT_DAYS:
        clock_ahead(monkeypatch, CLOCK_SHIFT_DAYS)
