#!/usr/bin/env python3
"""Smoke test of the running backend: every API route, against the real IB session.

Usage: scripts/smoke.py [--backend URL] [--orders SYMBOL] [--session-orders SYMBOL]
                        [--log logs/backend.log --since HH:MM]

Phase 1 (always, read-only): calls every read route and the option previews, and checks each
answer: the expected status, JSON with ``success``, non-empty data where data is expected, and no
broken numbers (NaN / inf, a ``Decimal(`` string: what an ib_async upgrade breaks first). Then it
compares the routes it called with the backend's own ``/openapi.json``: a route that is neither
called here nor listed in ``NOT_CALLED`` with its reason is a FAIL, so a new endpoint can't miss
the check.

Phase 2 (``--orders SYMBOL``, PAPER ONLY, places real paper orders, tagged ``e2e:smoke``):
refuses unless /health is paper_trading with a DU account, IB connected, live data and RTH, and
the symbol is $5-100, not held and nobody's (no algo owns or is pinned to it). Then: a resting
limit and a GTC stop-limit far from the market, each listed and cancelled; a 1-share marketable
buy, a protective stop, and ``/positions/close`` (which must cancel that stop and sell); it ends
flat with no working order on the symbol, whatever failed, and its fills go to ``excluded.json``
so the scorecard leaves them out. Announce it first: the orders show in TWS.

``--session-orders SYMBOL`` (PAPER ONLY, outside RTH: extended hours or overnight): the venue
check. One 1-share limit 10% under the bid, ``outside_rth``, routed as the algos route that
session (SMART in extended hours; overnight ``app/core/routing.overnight_venue()``: IBKR's
``OVERNIGHT`` venue until 2026-12-06, SMART from then, with ``includeEarly`` set by the backend
20:00-21:00), must be accepted (Submitted / PreSubmitted, not Inactive or Cancelled), and is
then cancelled. It never fills. Prints IB's messages on the order. Same guard as ``--orders``
but for the session. Run after the 12-06 cutover and after TWS upgrades; announce it first.

Phase 1b (always, read-only, harmless if a protection were missing): the request guard (a foreign
``Host`` is a 400, a cross-site POST a 403, a program's POST passes), resent POSTs (an unknown
``X-Request-Id`` marked ``X-Request-Retry`` is a 409; a known one gets the first answer), and
/health's ``mode`` / ``accounts`` / ``server_version`` (>= 228) / ``portfolio`` (synced) /
``ib_runtime`` blocks. Its POSTs cancel an order id that doesn't exist.

``--log``: the backend log's warnings and errors since ``--since`` (today), grouped, the IB codes
that are routine left out. Reported, never a FAIL.

Exit status 1 on any FAIL. The output is masked (backtest/redact.py). docs/full-check.md is the
whole check this script is part of.
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from backtest.redact import mask  # noqa: E402
from fee_probe import EXCLUDED, add_exclusions, algo_symbols, check_health  # noqa: E402

from app.core.orders.routing import include_early, overnight_venue  # noqa: E402

ACCEPTED = ("Submitted", "PreSubmitted")

REF = "e2e:smoke"

# Routes phase 1 never calls, with why. Everything else in /openapi.json must be called.
NOT_CALLED = {
    "POST /algos/{key}/start": "starts an algo: by hand, docs/full-check.md",
    "POST /algos/{key}/stop": "stops an algo: by hand, docs/full-check.md",
    "POST /backtests/run": "launches a backtest: by hand (dashboard form)",
    "POST /backtests/{run_id}/stop": "needs a running backtest",
    "DELETE /backtests/{run_id}": "deletes a result folder",
    "POST /options/order": "an option order: by hand, after a preview",
    "POST /options/strategy": "an option order: by hand, after a preview",
    "POST /options/positions/close/{con_id}": "needs an option position",
    "POST /allocator/settings": "changes the algos' sizes",
    "POST /news/tone": "needs requirements-news.txt and loads a 440 MB model",
    "POST /news/second-look": "a paid Claude call",
    "GET /allocator/size/{key}": "records the size as given to the algo",
    "POST /orders/bracket": "an order: by hand (dashboard ticket)",
    "POST /orders/cancel-all": "kill switch: cancels the algos' stops too",
    "POST /orders/market": "an order: --orders uses limits",
    "POST /orders/on-close": "an order for the closing auction: paper-tested by hand (MOC / LOC, cancelled)",
    "POST /orders/quick": "an order: market, sent without a dialog on paper",
    "POST /orders/trailing-stop": "an order: by hand",
    "POST /positions/close-all": "kill switch: closes the algos' positions too",
}
# Routes only --orders calls.
ORDER_ROUTES = {
    "POST /orders/limit",
    "POST /orders/stop",
    "POST /orders/cancel/{order_id}",
    "POST /positions/close/{symbol}",
}

# IB codes that are routine (farm status, no-subscription, cancels, pacing notes).
ROUTINE_IB = {2104, 2106, 2107, 2108, 2119, 2158, 2176, 162, 200, 202, 300, 321, 354, 366}
ROUTINE_IB |= {10089, 10090, 10167, 10168, 10197}


def bad_numbers(x, path: str = "$") -> list[str]:
    """Paths of NaN / inf floats and stringified Decimals / NaNs in a JSON document."""
    out = []
    broken_float = isinstance(x, float) and (math.isnan(x) or math.isinf(x))
    broken_str = isinstance(x, str) and ("Decimal(" in x or x in ("nan", "NaN", "inf", "Infinity"))
    if broken_float or broken_str:
        out.append(path)
    elif isinstance(x, dict):
        for k, v in x.items():
            out += bad_numbers(v, f"{path}.{k}")
    elif isinstance(x, list):
        for i, v in enumerate(x[:200]):
            out += bad_numbers(v, f"{path}[{i}]")
    return out


def problems_of(code, doc, raw: bytes, expect=(200,), nonempty=True, envelope=True) -> list[str]:
    """What is wrong with one answer: the status, JSON, the {success, data} envelope (not on
    / and /health), empty data where data is expected, broken numbers."""
    if code not in expect:
        return [f"HTTP {code} (expected {'/'.join(map(str, expect))}): {raw[:140]!r}"]
    if doc is None:
        return ["not JSON"]
    problems = []
    if code == 200 and envelope:
        if not doc.get("success"):
            problems.append(f"success false: {str(doc.get('detail'))[:120]}")
        if nonempty and doc.get("data") in (None, [], {}):
            problems.append("empty data")
    return problems + [f"bad number at {b}" for b in bad_numbers(doc)[:3]]


def route_of(method: str, path: str, routes: list[str]) -> str | None:
    """The openapi route ("GET /orders/{order_id}") a concrete call matches; a literal segment
    beats a parameter (/orders/open is not /orders/{order_id})."""
    path = urllib.parse.urlsplit(path).path
    best, best_params = None, 99
    for r in routes:
        m, template = r.split(" ", 1)
        if m != method:
            continue
        rx = "^" + re.sub(r"\\\{[^/]+?\\\}", "[^/]+", re.escape(template)) + "/?$"
        if re.match(rx, path) and template.count("{") < best_params:
            best, best_params = r, template.count("{")
    return best


def uncovered(routes: list[str], called: set[str], orders: bool) -> list[str]:
    skip = set(NOT_CALLED) | (set() if orders else ORDER_ROUTES)
    return sorted(r for r in routes if r not in called and r not in skip)


def log_summary(lines, since: str, routine=ROUTINE_IB) -> Counter:
    """Warnings / errors at or after ``since`` ("YYYY-MM-DD HH:MM"), numbers folded so repeats
    group; IB errors with a routine code left out."""
    out: Counter = Counter()
    for line in lines:
        if line[:16] < since or not re.search(r"WARNING|ERROR|Traceback", line):
            continue
        code = re.search(r"Error (\d+),", line)
        if code and int(code.group(1)) in routine:
            continue
        msg = line[24:] if line[:4].isdigit() else line
        out[re.sub(r"\d+(\.\d+)?", "#", msg.strip())[:160]] += 1
    return out


class Smoke:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.results: list[tuple[str, str, float, list[str]]] = []
        self.called: set[str] = set()
        self.routes: list[str] = []
        self.flaky: list[str] = []
        self.excluded = EXCLUDED

    def req(self, method: str, path: str, body=None, timeout: float = 120, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "X-Order-Ref": REF, **(headers or {})},
        )
        t0 = time.time()
        try:
            with urllib.request.urlopen(r, timeout=timeout) as f:
                raw, code = f.read(), f.status
        except urllib.error.HTTPError as e:
            raw, code = e.read(), e.code
        except (urllib.error.URLError, TimeoutError) as e:
            raw, code = str(e).encode(), 0
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
        return code, doc, raw, time.time() - t0

    def check(self, method, path, body=None, expect=(200,), nonempty=True, note="", envelope=True):
        """One call, judged by ``problems_of``. A GET that fails is asked once more: passing then
        is FLAKY (reported, not a FAIL; IB's history farm times out now and then)."""
        code, doc, raw, dt = self.req(method, path, body)
        route = route_of(method, path, self.routes)
        if route:
            self.called.add(route)
        problems = problems_of(code, doc, raw, expect, nonempty, envelope)
        tag = "FAIL" if problems else "OK  "
        if problems and method == "GET":
            code2, doc2, raw2, dt2 = self.req(method, path, body)
            if not problems_of(code2, doc2, raw2, expect, nonempty, envelope):
                self.flaky.append(f"{path}: {'; '.join(problems)}")
                tag, note = "FLKY", f"{note} first try: {'; '.join(problems)}, then OK".strip()
                code, doc, dt, problems = code2, doc2, dt + dt2, []
        self.results.append((method, path, dt, problems))
        print(mask(f"{tag} {dt:5.1f}s {method} {path} {note} {'; '.join(problems)}".rstrip()))
        return doc if code == 200 and doc else None

    # ---- phase 1
    def read_sweep(self) -> None:
        c = self.check
        c("GET", "/", envelope=False)
        c("GET", "/health", envelope=False)
        for p in ("/account/profile", "/account/portfolio", "/account/pnl", "/positions/"):
            c("GET", p)
        c("GET", "/orders/open", nonempty=False)
        ex = c("GET", "/orders/executions", nonempty=False)
        if ex and ex["data"]:
            c("GET", f"/orders/{ex['data'][-1]['orderId']}")
        c("GET", "/orders/999999999", expect=(404,))
        c("GET", "/positions/hedge/AAPL?quantity=100")
        c("GET", "/positions/hedge/AAPL?quantity=-50&price=200")
        for p in (
            "/market/quote/SPY",
            "/market/price/SPY",
            "/market/contract/AAPL",
            "/market/history/SPY?bar_size=1%20min&duration=3600%20S&use_rth=false",
            "/market/history/SPY?bar_size=1%20day&duration=1%20M&adjusted=true",
            "/market/history/SPY?bar_size=5%20mins&duration=1%20D&end=2026-11-27",
            "/market/history/SPY?bar_size=1%20min&duration=1800%20S&quotes=true",
            "/market/history/VIX?bar_size=1%20day&duration=1%20M&index=CBOE",
            "/market/rvol/SPY",
            "/market/ssr/AAPL",
            "/fundamentals/",
            "/fundamentals/AAPL?quarters=2",
            "/short-interest/SPY?periods=2",
            "/earnings/",
            "/earnings/AAPL",
            "/market/flow/SPY?seconds=60&anchor=last",
        ):
            c("GET", p)
        active = c("GET", "/market/depth/active", nonempty=False)
        books = [b.get("symbol") for b in (active or {}).get("data") or [] if isinstance(b, dict)]
        if books:  # peek only: never takes one of the 3 depth lines
            c("GET", f"/market/depth/{books[0]}?peek=true")
        else:
            c("GET", "/market/depth/SPY?peek=true", expect=(404,), note="(no book streaming)")
        c("GET", "/market/quote/NOTASYMBOLX", expect=(404,))
        c("GET", "/market/ticks/SPY", nonempty=False, note="(SPY: the Tick Recorder's stream)")
        c("GET", "/options/strategies")
        ch = c("GET", "/options/chain/SPY")
        if ch:
            exp = ch["data"]["expirations"][min(3, len(ch["data"]["expirations"]) - 1)]
            strikes = ch["data"]["strikes"]
            c("GET", f"/options/chain/SPY?expiry={exp}")
            c("GET", f"/options/quotes/SPY?expiry={exp}&right=P&around=3")
            leg = {"expiry": exp, "strike": float(strikes[len(strikes) // 2]), "right": "C"}
            c(
                "POST",
                "/options/order/preview",
                {"symbol": "SPY", "legs": [{**leg, "action": "BUY", "ratio": 1}]},
            )
        c("GET", "/options/regime/SPY")
        c("GET", "/options/recommend/SPY?quantity=1&dte=30")
        c("GET", "/options/positions", nonempty=False)
        c(
            "POST",
            "/options/strategy/preview",
            {"symbol": "SPY", "strategy": "iron_condor", "quantity": 1},
        )
        c("POST", "/options/strategy/preview", {"symbol": "QQQ", "strategy": "auto", "quantity": 1})
        c("GET", "/futures/markets")
        c("GET", "/futures/positions", nonempty=False)
        c("GET", "/futures/chain/MES")
        act = c("GET", "/futures/active/MES")
        con_id = (((act or {}).get("data") or {}).get("hold") or {}).get("conId")
        if con_id:
            c("GET", f"/futures/history/{con_id}?duration=1%20M")
            c("GET", f"/futures/quote/{con_id}", note="(not live without CME real-time data)")
        c("GET", "/news/providers")
        c("GET", "/news/feed?limit=5")
        c("GET", "/news/decisions?limit=5")
        c("GET", "/news/share-sales/AAPL?since=2026-12-01T16:00")
        h = c("GET", "/news/headlines/AAPL?total_results=5")
        if h and h["data"]:
            a = h["data"][0]
            c(
                "GET",
                f"/news/article/{a['providerCode']}/{urllib.parse.quote(a['articleId'], safe='')}",
            )
        wl = c("GET", "/watchlist/", nonempty=False)
        c("GET", "/watchlist/scan-codes")
        c("GET", "/watchlist/top-trade-rate", nonempty=False, note="(empty outside RTH)")
        c("GET", "/watchlist/most-active?limit=10", nonempty=False)
        c("GET", "/watchlist/scan/HOT_BY_VOLUME?limit=10&price_above=5", nonempty=False)
        c("GET", "/watchlist/scan/HIGH_OPEN_GAP?limit=10&filter=changePercAbove=3", nonempty=False)
        c("POST", "/watchlist/reload", nonempty=False)
        names = ((wl or {}).get("data") or {}).get("watchlists") or []
        name = names[0] if names else None
        if isinstance(name, dict):
            name = name.get("name")
        if name:
            c("GET", f"/watchlist/{urllib.parse.quote(str(name))}")
        else:
            c("GET", "/watchlist/NO_SUCH_LIST", expect=(404,), note="(no saved watchlist)")
        c("GET", "/algos/")
        c("GET", "/algos/top_trade_rate/log?lines=20")
        c("GET", "/algos/nope/log", expect=(404,))
        c("GET", "/agents/decisions", nonempty=False)
        c("GET", "/allocator/")
        bt = c("GET", "/backtests/")
        c("GET", "/backtests/scorecard")
        c("GET", "/backtests/calendar", nonempty=False)
        runs = ((bt or {}).get("data") or {}).get("runs") or []
        if runs:
            c("GET", f"/backtests/{runs[0]['id']}")
        c("GET", "/backtests/bars/SPY?start=2026-11-27T09:30&end=2026-11-27T10:30", nonempty=False)

    # ---- phase 1b: the request guard, resent POSTs and /health's blocks (read-only)
    def protections(self) -> None:
        """Each call here is harmless if the protection it checks were missing: the POSTs cancel an
        order id that doesn't exist, so one a guard let through answers ``cancelled: false`` and changes
        nothing."""
        nobody = "/orders/cancel/999999999"
        rid = f"smoke-{os.getpid()}-{time.time():.0f}"
        cases = [
            # (what, method, path, headers, expected status)
            ("foreign Host refused", "GET", "/health", {"Host": "smoke.invalid"}, (400,)),
            (
                "cross-site POST refused",
                "POST",
                nobody,
                {"Origin": "https://smoke.invalid"},
                (403,),
            ),
            # an unknown id: 200 with cancelled false (the route's answer for an order not open)
            ("program POST (no Origin) passes the guard", "POST", nobody, {}, (200,)),
            (
                "unknown request id resent: 409, nothing runs",
                "POST",
                nobody,
                {"X-Request-Id": rid + "-unknown", "X-Request-Retry": "1"},
                (409,),
            ),
        ]
        for what, method, path, hdrs, expect in cases:
            code, _, _, dt = self.req(method, path, {}, headers=hdrs)
            problems = (
                [] if code in expect else [f"status {code}, expected {'/'.join(map(str, expect))}"]
            )
            self.results.append(("GUARD", what, dt, problems))
            print(
                mask(
                    f"{'FAIL' if problems else 'OK  '} {dt:5.1f}s GUARD {what} {'; '.join(problems)}".rstrip()
                )
            )
        # A POST with an id, then the same id marked as a resend: the stored answer, not a 409.
        first = self.req("POST", nobody, {}, headers={"X-Request-Id": rid})
        again = self.req("POST", nobody, {}, headers={"X-Request-Id": rid, "X-Request-Retry": "1"})
        problems = []
        if again[0] == 409:
            problems.append("a known request id answered 409: the first answer wasn't kept")
        elif (again[0], again[1]) != (first[0], first[1]):
            problems.append(f"resend answered {again[0]} {again[1]}, first {first[0]} {first[1]}")
        self.results.append(
            ("GUARD", "resent POST gets the first answer", first[3] + again[3], problems)
        )
        print(
            mask(
                f"{'FAIL' if problems else 'OK  '} GUARD resent POST gets the first answer {'; '.join(problems)}".rstrip()
            )
        )
        _, h, _, _ = self.req("GET", "/health")
        h = h or {}
        problems = [
            f"/health lacks {k}"
            for k in (
                "mode",
                "accounts",
                "server_version",
                "portfolio",
                "ib_runtime",
                "market_data",
            )
            if k not in h
        ]
        sv = h.get("server_version")
        if isinstance(sv, int) and sv < 228:
            problems.append(f"server_version {sv} < 228: overnight includeEarly needs TWS 10.53")
        port = h.get("portfolio") or {}
        if port and not port.get("synced", True):
            problems.append(
                f"portfolio not synced: missing {port.get('missing')} for {port.get('missing_s')} s"
            )
        self.results.append(("GUARD", "/health blocks", 0.0, problems))
        print(mask(f"{'FAIL' if problems else 'OK  '} GUARD /health mode {h.get('mode')} server_version {sv} "
                   f"portfolio synced {port.get('synced')} {'; '.join(problems)}".rstrip()))  # fmt: skip

    # ---- phase 2
    def guard(self, sym: str, sessions=("RTH",)) -> list[str]:
        _, health, _, _ = self.req("GET", "/health")
        bad = [b for b in check_health(health or {}) if not b.startswith("session is ")]
        if (health or {}).get("session") not in sessions:
            bad.append(f"session is {(health or {}).get('session')}, not {'/'.join(sessions)}")
        _, pos, _, _ = self.req("GET", "/positions/")
        _, algos, _, _ = self.req("GET", "/algos/")
        _, q, _, _ = self.req("GET", f"/market/quote/{sym}")
        if sym in {p["symbol"] for p in (pos or {}).get("data") or []}:
            bad.append(f"{sym} is held by the account")
        if sym in algo_symbols((algos or {}).get("data") or []):
            bad.append(f"{sym} is an algo's symbol (owned or in its paper set)")
        quote = (q or {}).get("data") or {}
        bid, ask = quote.get("bid"), quote.get("ask")
        if not quote.get("live") or not bid or not ask or ask < bid:
            bad.append(f"{sym} has no live two-sided quote")
        elif not 5 <= (bid + ask) / 2 <= 100:
            bad.append(f"{sym} is outside $5-100")
        return bad

    def wait_status(self, oid, done=("Cancelled", "ApiCancelled", "Filled", "Inactive"), secs=15):
        status = None
        for _ in range(secs * 2):
            d = self.req("GET", f"/orders/{oid}")[1]
            status = ((d or {}).get("data") or {}).get("status")
            if status in done:
                break
            time.sleep(0.5)
        return status

    def held(self, sym: str) -> float:
        d = self.req("GET", "/positions/")[1] or {}
        return sum(float(p["position"]) for p in d.get("data") or [] if p["symbol"] == sym)

    def wait_held(self, sym: str, want: float, tries: int = 30) -> float:
        """The position once it reads ``want``, polled every 0.5 s up to ``tries`` times
        (positions lag the order status); the last read otherwise."""
        held = self.held(sym)
        for _ in range(tries - 1):
            if held == want:
                break
            time.sleep(0.5)
            held = self.held(sym)
        return held

    def expect(self, ok: bool, what: str) -> None:
        self.results.append(("ORDER", what, 0.0, [] if ok else ["failed"]))
        print(("OK  " if ok else "FAIL") + "  order: " + what)

    def order_round_trip(self, sym: str) -> None:
        q = self.req("GET", f"/market/quote/{sym}")[1]["data"]
        far = round(q["bid"] * 0.9, 2)
        try:
            for kind, body in (
                (
                    "resting limit",
                    (
                        "/orders/limit",
                        {"symbol": sym, "action": "BUY", "quantity": 1, "limit_price": far},
                    ),
                ),
                (
                    "GTC stop-limit",
                    (
                        "/orders/stop",
                        {
                            "symbol": sym,
                            "action": "SELL",
                            "quantity": 1,
                            "stop_price": far,
                            "limit_price": round(far - 0.1, 2),
                            "tif": "GTC",
                        },
                    ),
                ),
            ):
                d = self.check("POST", body[0], body[1])
                oid = (d or {}).get("data", {}).get("orderId")
                if not oid:
                    continue
                time.sleep(2)
                o = self.check("GET", f"/orders/{oid}")
                self.expect(
                    (o or {}).get("data", {}).get("orderRef") == REF, f"{kind} {oid} carries {REF}"
                )
                listed = self.req("GET", "/orders/open")[1]["data"]
                self.expect(
                    any(x["orderId"] == oid for x in listed), f"{kind} {oid} in /orders/open"
                )
                self.check("POST", f"/orders/cancel/{oid}")
                self.expect(
                    self.wait_status(oid) in ("Cancelled", "ApiCancelled"),
                    f"{kind} {oid} cancelled",
                )

            buy = {
                "symbol": sym,
                "action": "BUY",
                "quantity": 1,
                "limit_price": round(q["ask"] + 0.05, 2),
                "wait_fill": True,
            }
            d = self.check("POST", "/orders/limit", buy)
            oid = (d or {}).get("data", {}).get("orderId")
            self.expect(
                bool(oid) and self.wait_status(oid) == "Filled", f"marketable buy {oid} filled"
            )
            # IB reports the position a moment after the order's Filled status (12-03: one read
            # right after the fill saw none, the close a second later sold the share).
            self.expect(self.wait_held(sym, 1) == 1, f"position {sym} = 1")
            stop = {"symbol": sym, "action": "SELL", "quantity": 1, "stop_price": far, "tif": "GTC"}
            sid = ((self.check("POST", "/orders/stop", stop) or {}).get("data") or {}).get(
                "orderId"
            )
            time.sleep(2)
            closed = (self.check("POST", f"/positions/close/{sym}") or {}).get("data") or {}
            self.expect(
                sid in (closed.get("cancelledOrders") or []), f"close cancelled the stop {sid}"
            )
            self.expect(self.wait_held(sym, 0) == 0, f"{sym} flat after the close")
            fills = [
                e
                for e in self.req("GET", "/orders/executions")[1]["data"]
                if e["symbol"] == sym and e.get("orderRef") == REF
            ]
            self.expect(
                len(fills) >= 2 and all(e.get("commission") is not None for e in fills),
                "fills carry commissions",
            )
            self.expect(
                any(e.get("arrivalBid") for e in fills), "the buy carries its arrival quote"
            )
            day = datetime.now().strftime("%Y-%m-%d")
            n = add_exclusions(self.excluded, fills, day, "smoke test")
            print(f"      {n} smoke fill(s) added to excluded.json (the scorecard leaves them out)")
        finally:
            self.cleanup(sym)

    def session_probe(self, sym: str) -> None:
        """A far outside-RTH limit through the session's venue: accepted, then cancelled."""
        session = (self.req("GET", "/health")[1] or {}).get("session")
        venue = "SMART" if session == "EXT" else overnight_venue()
        q = self.req("GET", f"/market/quote/{sym}")[1]["data"]
        body = {
            "symbol": sym,
            "action": "BUY",
            "quantity": 1,
            "limit_price": round(q["bid"] * 0.9, 2),
            "outside_rth": True,
            "tif": "DAY",
            "exchange": venue,
        }
        early = venue == "SMART" and include_early("SMART", True)
        print(f"--- {session} venue check on {sym}: {venue}" + (" + includeEarly" if early else ""))
        try:
            d = self.check("POST", "/orders/limit", body)
            oid = ((d or {}).get("data") or {}).get("orderId")
            if not oid:
                self.expect(False, f"{session} limit via {venue} placed")
                return
            status = self.wait_status(
                oid, done=(*ACCEPTED, "Cancelled", "ApiCancelled", "Inactive"), secs=8
            )
            if status in ACCEPTED:  # a venue refusal can follow the first Submitted
                time.sleep(3)
            o = (self.req("GET", f"/orders/{oid}")[1] or {}).get("data") or {}
            status = o.get("status", status)
            for m in o.get("messages") or []:
                print(mask(f"      IB: {m}"))
            self.expect(
                status in ACCEPTED, f"{session} limit {oid} via {venue} accepted ({status})"
            )
            if status in ACCEPTED:
                self.check("POST", f"/orders/cancel/{oid}")
                self.expect(
                    self.wait_status(oid) in ("Cancelled", "ApiCancelled"), f"limit {oid} cancelled"
                )
        finally:
            self.cleanup(sym)

    def cleanup(self, sym: str) -> None:
        """Cancel our working orders on sym and close what we hold of it."""
        for o in (self.req("GET", "/orders/open")[1] or {}).get("data") or []:
            if o["symbol"] == sym and o.get("orderRef") == REF:
                self.req("POST", f"/orders/cancel/{o['orderId']}")
        if self.held(sym):
            self.req("POST", f"/positions/close/{sym}")
            time.sleep(5)
        left = [
            o["orderId"] for o in self.req("GET", "/orders/open")[1]["data"] if o["symbol"] == sym
        ]
        self.expect(
            not self.held(sym) and not left, f"cleanup: {sym} flat, no working order ({left})"
        )


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--backend", default=os.environ.get("BACKEND_URL", "http://localhost:8000"))
    ap.add_argument(
        "--orders", metavar="SYMBOL", help="also run the paper order round trip on SYMBOL"
    )
    ap.add_argument(
        "--session-orders",
        metavar="SYMBOL",
        help="outside RTH: a far limit through the session's venue, accepted then cancelled",
    )
    ap.add_argument("--log", help="backend log to summarize (e.g. logs/backend.log)")
    ap.add_argument(
        "--since", default=datetime.now().strftime("%H:%M"), help="HH:MM today, or YYYY-MM-DD HH:MM"
    )
    args = ap.parse_args()

    s = Smoke(args.backend)
    _, spec, _, _ = s.req("GET", "/openapi.json")
    if not spec:
        print(f"FAIL backend not reachable at {args.backend}")
        return 1
    s.routes = [f"{m.upper()} {p}" for p, ops in spec["paths"].items() for m in ops]
    s.read_sweep()
    s.protections()

    ran_orders = False
    if args.orders:
        sym = args.orders.upper()
        bad = s.guard(sym)
        if bad:
            print("FAIL  order round trip refused: " + "; ".join(bad))
            s.results.append(("ORDER", "guard", 0.0, bad))
        else:
            print(f"--- paper order round trip on {sym} (tag {REF})")
            s.order_round_trip(sym)
            ran_orders = True

    if args.session_orders:
        sym = args.session_orders.upper()
        bad = s.guard(sym, sessions=("EXT", "OVERNIGHT"))
        if bad:
            print("FAIL  venue check refused: " + "; ".join(bad))
            s.results.append(("ORDER", "guard", 0.0, bad))
        else:
            s.session_probe(sym)

    missing = uncovered(s.routes, s.called, ran_orders)
    for r in missing:
        print(f"FAIL  route not checked: {r} (call it in read_sweep or list it in NOT_CALLED)")

    if args.log:
        since = args.since if len(args.since) > 5 else f"{datetime.now():%Y-%m-%d} {args.since}"
        with open(args.log, errors="replace") as fh:
            summary = log_summary(fh, since)
        print(f"--- {args.log} since {since}: {sum(summary.values())} warning/error lines")
        for msg, n in summary.most_common(15):
            print(mask(f"  {n:5d}  {msg}"))

    fails = [r for r in s.results if r[3]] + missing
    slow = sorted(((round(r[2], 1), r[1]) for r in s.results), reverse=True)[:3]
    print(
        f"\n{len(s.results)} checks, {len(fails)} FAIL, {len(s.flaky)} FLAKY; "
        f"{len(s.called)} of {len(s.routes)} routes called; slowest {slow}"
    )
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
