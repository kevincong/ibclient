"""scripts/smoke.py: its answer checks, route coverage, log summary and order guard. No IBKR, no
backend: the HTTP layer is replaced."""

import importlib.util
import math
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "smoke.py"
spec = importlib.util.spec_from_file_location("smoke", SCRIPT)
sm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sm)

ROUTES = [
    "GET /orders/open",
    "GET /orders/{order_id}",
    "GET /market/quote/{symbol}",
    "POST /orders/limit",
    "POST /orders/cancel/{order_id}",
    "POST /orders/stop",
    "POST /positions/close/{symbol}",
    "POST /orders/cancel-all",
]


def test_broken_numbers_are_found_anywhere_in_the_answer():
    doc = {"data": [{"bid": 1.0, "ask": math.nan}, {"qty": "Decimal('3')"}], "x": {"y": math.inf}}
    assert sorted(sm.bad_numbers(doc)) == ["$.data[0].ask", "$.data[1].qty", "$.x.y"]
    assert sm.bad_numbers({"data": [1, 2.5, "SPY", None]}) == []


def test_problems_of_judges_status_envelope_and_data():
    ok = {"success": True, "data": [1]}
    assert sm.problems_of(200, ok, b"") == []
    assert sm.problems_of(500, None, b"boom")[0].startswith("HTTP 500")
    assert sm.problems_of(404, {"success": False}, b"", expect=(404,)) == []
    assert sm.problems_of(200, None, b"<html>") == ["not JSON"]
    assert sm.problems_of(200, {"success": True, "data": []}, b"") == ["empty data"]
    assert sm.problems_of(200, {"success": True, "data": []}, b"", nonempty=False) == []
    assert "success false" in sm.problems_of(200, {"success": False, "data": [1]}, b"")[0]
    # / and /health have no envelope
    assert sm.problems_of(200, {"status": "healthy"}, b"", envelope=False) == []


def test_a_literal_segment_beats_a_parameter():
    assert sm.route_of("GET", "/orders/open", ROUTES) == "GET /orders/open"
    assert sm.route_of("GET", "/orders/123", ROUTES) == "GET /orders/{order_id}"
    assert sm.route_of("GET", "/market/quote/SPY?x=1", ROUTES) == "GET /market/quote/{symbol}"
    assert sm.route_of("POST", "/orders/open", ROUTES) is None


def test_a_route_neither_called_nor_listed_fails_the_run():
    called = {"GET /orders/open", "GET /orders/{order_id}", "GET /market/quote/{symbol}"}
    # cancel-all is in NOT_CALLED; the order routes count only when the round trip ran
    assert sm.uncovered(ROUTES, called, orders=False) == []
    assert sm.uncovered(ROUTES, called, orders=True) == sorted(sm.ORDER_ROUTES)
    assert sm.uncovered([*ROUTES, "GET /market/new"], called, orders=False) == ["GET /market/new"]


def test_log_summary_groups_repeats_and_skips_routine_ib_codes():
    lines = [
        "2026-12-02 17:59:59,000 WARNING old line before since",
        "2026-12-02 18:00:01,000 WARNING ib_async.ib: reqHistoricalData: Timeout for reqId 12",
        "2026-12-02 18:00:02,000 WARNING ib_async.ib: reqHistoricalData: Timeout for reqId 13",
        "2026-12-02 18:00:03,000 ERROR ib_async.wrapper: Error 2104, reqId -1: farm OK",
        "2026-12-02 18:00:04,000 ERROR ib_async.wrapper: Error 10148, reqId 9: cannot cancel",
        "2026-12-02 18:00:05,000 INFO all fine",
    ]
    out = sm.log_summary(lines, "2026-12-02 18:00")
    assert sum(out.values()) == 3
    assert max(out.values()) == 2  # the two timeouts are one group
    assert any("Error #" in k for k in out)  # 10148 kept, 2104 dropped


class FakeSmoke(sm.Smoke):
    def __init__(self, answers):
        super().__init__("http://x")
        self.answers, self.asked = answers, []

    def req(self, method, path, body=None, timeout=120, headers=None):
        self.asked.append((method, path))
        return 200, self.answers[path.split("?")[0]], b"", 0.0


HEALTH = {
    "mode": "paper_trading",
    "accounts": ["DU1"],
    "ib_connected": True,
    "market_data": {"live": True},
    "session": "RTH",
}
QUOTE = {"data": {"bid": 23.0, "ask": 23.02, "live": True}}


def smoke(health=HEALTH, positions=(), algos=(), quote=QUOTE):
    return FakeSmoke(
        {
            "/health": health,
            "/positions/": {"data": list(positions)},
            "/algos/": {"data": list(algos)},
            "/market/quote/T": quote,
        }
    )


def test_order_guard_needs_paper_rth_and_a_symbol_nobody_trades():
    assert smoke().guard("T") == []
    assert smoke(health={**HEALTH, "accounts": ["U1"]}).guard("T")
    assert smoke(health={**HEALTH, "session": "OVERNIGHT"}).guard("T")
    assert smoke(positions=[{"symbol": "T", "position": 1}]).guard("T")
    assert smoke(algos=[{"owned": {"T": 3}}]).guard("T")
    assert smoke(algos=[{"run_env": {"PAIR_SYMBOLS": "XLK:T"}}]).guard("T")
    assert smoke(quote={"data": {"bid": 1.0, "ask": 1.01, "live": True}}).guard("T")  # < $5
    assert smoke(quote={"data": {"bid": 23.0, "ask": 23.02, "live": False}}).guard("T")


def test_a_get_that_passes_on_its_second_try_is_flaky_not_failed():
    s = sm.Smoke("http://x")
    s.routes = ["GET /market/history/{symbol}"]
    answers = iter([(200, {"success": True, "data": []}), (200, {"success": True, "data": [1]})])
    s.req = lambda m, p, b=None, timeout=120: (*next(answers), b"", 0.1)
    assert s.check("GET", "/market/history/SPY") == {"success": True, "data": [1]}
    assert s.results[-1][3] == [] and len(s.flaky) == 1
    assert s.called == {"GET /market/history/{symbol}"}


class FakeBroker(sm.Smoke):
    """A backend holding orders and one symbol's position: limits at or above the ask fill,
    others rest; /positions/close cancels resting SELL orders and sells what is held."""

    def __init__(self, tmp_path, fail_close=False):
        super().__init__("http://x")
        self.routes = [*ROUTES, "GET /orders/executions", "GET /positions/"]
        self.excluded = str(tmp_path / "excluded.json")
        self.orders, self.fills, self.pos, self.next = {}, [], 0, 100
        self.fail_close = fail_close

    def req(self, method, path, body=None, timeout=120):
        ok = lambda data: (200, {"success": True, "data": data}, b"", 0.0)  # noqa: E731
        p = path.split("?")[0]
        if p == "/market/quote/T":
            return ok({"bid": 23.0, "ask": 23.02, "live": True})
        if p == "/positions/":
            return ok([{"symbol": "T", "position": float(self.pos)}] if self.pos else [])
        if p == "/orders/open":
            return ok([o for o in self.orders.values() if o["status"] == "Submitted"])
        if p == "/orders/executions":
            return ok(self.fills)
        if method == "POST" and p in ("/orders/limit", "/orders/stop"):
            self.next += 1
            o = {**body, "orderId": self.next, "status": "Submitted", "orderRef": sm.REF}
            self.orders[self.next] = o
            if p == "/orders/limit" and body["limit_price"] >= 23.02:
                self._fill(o, 1, 23.02)
            return ok({"orderId": self.next})
        if p.startswith("/orders/cancel/"):
            oid = int(p.rsplit("/", 1)[1])
            self.orders[oid]["status"] = "Cancelled"
            return ok({"orderId": oid, "cancelled": True})
        if p.startswith("/orders/"):
            return ok(self.orders[int(p.rsplit("/", 1)[1])])
        if p == "/positions/close/T":
            if self.fail_close:
                return 500, {"success": False, "detail": "boom"}, b"boom", 0.0
            gone = [
                i
                for i, o in self.orders.items()
                if o["status"] == "Submitted" and o["action"] == "SELL"
            ]
            for i in gone:
                self.orders[i]["status"] = "Cancelled"
            self._fill({"action": "SELL", "orderId": 999}, -self.pos, 23.0)
            return ok({"cancelledOrders": gone})
        raise AssertionError(path)

    def _fill(self, o, signed, price):
        o["status"] = "Filled"
        self.pos += signed
        n = len(self.fills)
        self.fills.append(
            {
                "symbol": "T",
                "orderRef": sm.REF,
                "execId": f"e{n}",
                "side": o["action"],
                "commission": 1.0,
                "arrivalBid": 23.0 if signed > 0 else None,
            }
        )


def test_round_trip_ends_flat_and_excludes_its_fills(tmp_path, monkeypatch):
    monkeypatch.setattr(sm.time, "sleep", lambda s: None)
    b = FakeBroker(tmp_path)
    b.order_round_trip("T")
    assert [r for r in b.results if r[3]] == []  # every step passed
    assert b.pos == 0 and not [o for o in b.orders.values() if o["status"] == "Submitted"]
    assert (tmp_path / "excluded.json").read_text().count("smoke test") == 2


def test_round_trip_cleans_up_when_a_step_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(sm.time, "sleep", lambda s: None)
    b = FakeBroker(tmp_path, fail_close=True)
    b.order_round_trip("T")  # a failed step is reported, never raised
    assert [r for r in b.results if r[3]]  # reported as failures
    # cleanup cancelled the working stop; the close failed, so the share is still reported
    assert not [o for o in b.orders.values() if o["status"] == "Submitted"]
    assert any("cleanup" in r[1] and r[3] for r in b.results)


class LaggingBroker(FakeBroker):
    """IB reports a fill's position a few reads after the order's Filled status."""

    def __init__(self, tmp_path, lag=2):
        super().__init__(tmp_path)
        self.lag, self.shown, self.pending = lag, 0, 0

    def req(self, method, path, body=None, timeout=120):
        if path.split("?")[0] == "/positions/":
            if self.shown != self.pos:
                self.pending += 1
                if self.pending > self.lag:
                    self.shown, self.pending = self.pos, 0
            data = [{"symbol": "T", "position": float(self.shown)}] if self.shown else []
            return 200, {"success": True, "data": data}, b"", 0.0
        return super().req(method, path, body, timeout)


def test_round_trip_waits_for_the_position_after_the_fill(tmp_path, monkeypatch):
    monkeypatch.setattr(sm.time, "sleep", lambda s: None)
    b = LaggingBroker(tmp_path)
    b.order_round_trip("T")
    assert [r for r in b.results if r[3]] == []  # "position T = 1" waits for IB's report
    assert b.pos == 0


class FakeVenue(FakeBroker):
    """FakeBroker plus a session and a venue that may refuse the order (IB: Inactive)."""

    def __init__(self, tmp_path, session="OVERNIGHT", refuse=False):
        super().__init__(tmp_path)
        self.session, self.refuse, self.placed = session, refuse, []

    def req(self, method, path, body=None, timeout=120):
        if path == "/health":
            return 200, {**HEALTH, "session": self.session}, b"", 0.0
        if method == "POST" and path == "/orders/limit":
            self.placed.append(body)
            out = super().req(method, path, body, timeout)
            o = self.orders[self.next]
            if self.refuse:
                o.update(status="Inactive", messages=["Error 10311: venue discontinued"])
            return out
        return super().req(method, path, body, timeout)


def test_session_guard_wants_extended_or_overnight():
    assert smoke(health={**HEALTH, "session": "OVERNIGHT"}).guard("T", ("EXT", "OVERNIGHT")) == []
    assert smoke(health={**HEALTH, "session": "EXT"}).guard("T", ("EXT", "OVERNIGHT")) == []
    assert smoke().guard("T", ("EXT", "OVERNIGHT"))  # RTH: refused
    assert smoke(health={**HEALTH, "session": "CLOSED"}).guard("T", ("EXT", "OVERNIGHT"))
    assert smoke(health={**HEALTH, "session": "OVERNIGHT", "accounts": ["U1"]}).guard(
        "T", ("EXT", "OVERNIGHT")
    )


def test_session_probe_routes_like_the_algos_and_cancels(tmp_path, monkeypatch):
    monkeypatch.setattr(sm.time, "sleep", lambda s: None)
    monkeypatch.setattr(sm, "overnight_venue", lambda: "SMART")
    b = FakeVenue(tmp_path)
    b.session_probe("T")
    body = b.placed[0]
    assert body["exchange"] == "SMART" and body["outside_rth"] and body["limit_price"] == 20.7
    assert [r for r in b.results if r[3]] == []
    assert all(o["status"] == "Cancelled" for o in b.orders.values()) and b.pos == 0
    ext = FakeVenue(tmp_path, session="EXT")
    monkeypatch.setattr(sm, "overnight_venue", lambda: "OVERNIGHT")
    ext.session_probe("T")
    assert ext.placed[0]["exchange"] == "SMART"  # extended hours: SMART whatever the night venue


def test_session_probe_fails_when_the_venue_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(sm.time, "sleep", lambda s: None)
    monkeypatch.setattr(sm, "overnight_venue", lambda: "OVERNIGHT")
    b = FakeVenue(tmp_path, refuse=True)
    b.session_probe("T")
    assert b.placed[0]["exchange"] == "OVERNIGHT"
    assert any("accepted (Inactive)" in r[1] and r[3] for r in b.results)


def _paths_in_smoke() -> set[tuple[str, str]]:
    """(method, path) of every call written in smoke.py: c("GET", "/x"), s.check("POST", f"/y/{z}")
    ...; an f-string's values become "X"."""
    import ast

    out = set()
    for node in ast.walk(ast.parse(SCRIPT.read_text())):
        if not isinstance(node, ast.Call) or len(node.args) < 2:
            continue
        m, p = node.args[0], node.args[1]
        if not (isinstance(m, ast.Constant) and m.value in ("GET", "POST", "DELETE", "PUT")):
            continue
        if isinstance(p, ast.Constant) and isinstance(p.value, str):
            out.add((m.value, p.value))
        elif isinstance(p, ast.JoinedStr):
            out.add(
                (
                    m.value,
                    "".join(v.value if isinstance(v, ast.Constant) else "X" for v in p.values),
                )
            )
        elif isinstance(p, ast.Name):  # a loop over literal paths: c("GET", p)
            for loop in ast.walk(ast.parse(SCRIPT.read_text())):
                if isinstance(loop, ast.For) and getattr(loop.target, "id", None) == p.id:
                    for e in getattr(loop.iter, "elts", []):
                        if isinstance(e, ast.Constant) and isinstance(e.value, str):
                            out.add((m.value, e.value))
    return out


def test_every_backend_route_is_called_by_smoke_or_listed_with_its_reason():
    """The live run fails on a route nobody calls; this catches it in CI (GET /market/ssr/{symbol},
    PR #351, was found only by the 12-06 overnight probe)."""
    from main import app

    routes = [f"{m.upper()} {p}" for p, ops in app.openapi()["paths"].items() for m in ops]
    called = {sm.route_of(m, p, routes) for m, p in _paths_in_smoke()} - {None}
    missing = sm.uncovered(routes, called, orders=True)
    assert missing == [], f"call these in read_sweep or list them in NOT_CALLED: {missing}"


class GuardedBackend(sm.Smoke):
    """The request guard and the resent-POST store as the backend runs them, each switchable off."""

    def __init__(self, guard=True, store=True, health=None):
        super().__init__("http://x")
        self.guard, self.store, self.seen = guard, store, {}
        self.health = health if health is not None else {**HEALTH, "server_version": 228,
                                                          "portfolio": {"synced": True}, "ib_runtime": {}}  # fmt: skip

    def req(self, method, path, body=None, timeout=120, headers=None):
        h = headers or {}
        if self.guard and h.get("Host", "localhost") != "localhost":
            return 400, {"success": False}, b"", 0.0
        if self.guard and method == "POST" and "Origin" in h:
            return 403, {"success": False}, b"", 0.0
        rid = h.get("X-Request-Id")
        if self.store and rid:
            if rid in self.seen:
                return self.seen[rid]
            if h.get("X-Request-Retry") == "1":
                return 409, {"success": False}, b"", 0.0
        if path == "/health":
            return 200, self.health, b"", 0.0
        ans = (200, {"success": True, "data": {"cancelled": False, "n": len(self.seen)}}, b"", 0.0)
        if self.store and rid:
            self.seen[rid] = ans
        return ans


def _fails(s):
    s.protections()
    return [r[1] for r in s.results if r[3]]


def test_protections_pass_on_a_guarded_backend():
    assert _fails(GuardedBackend()) == []


def test_protections_fail_without_the_request_guard():
    assert set(_fails(GuardedBackend(guard=False))) == {
        "foreign Host refused",
        "cross-site POST refused",
    }


def test_protections_fail_without_the_resent_post_store():
    """A no-op cancel answers alike whether it ran once or twice, so the 409 for an unknown id is
    what shows the store is there; the resend check shows a known id isn't refused."""
    assert _fails(GuardedBackend(store=False)) == ["unknown request id resent: 409, nothing runs"]


def test_a_known_request_id_refused_as_unknown_fails():
    s = GuardedBackend()
    s.seen = type("Forgets", (dict,), {"__setitem__": lambda self, k, v: None})()
    assert "resent POST gets the first answer" in _fails(s)


def test_protections_flag_an_old_tws_and_an_unsynced_portfolio():
    health = {**HEALTH, "server_version": 220, "portfolio": {"synced": False, "missing": ["T"]},
              "ib_runtime": {}}  # fmt: skip
    assert _fails(GuardedBackend(health=health)) == ["/health blocks"]


def test_protections_flag_missing_health_blocks():
    s = GuardedBackend(health=dict(HEALTH))
    s.protections()
    (row,) = [r for r in s.results if r[1] == "/health blocks"]
    assert "/health lacks ib_runtime" in row[3] and "/health lacks server_version" in row[3]
