"""Simulate the algo against a fake backend to prove the new guarantees:
1. cancel-replace: an unfilled/partial limit is cancelled, never left resting
2. hard cap: entries only top up to target notional (no 2-3x accumulation)
3. fail-safe pricing: /market/price 500 falls back to bar close / last good,
   and the stop stays verifiable through the outage
"""

import asyncio
import sys

sys.path.insert(0, "/home/user/ibclient/backend")
import importlib.util

spec = importlib.util.spec_from_file_location(
    "algo", "/home/user/ibclient/backend/algo/soxl_soxs_momentum_algo.py"
)
algo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(algo)


class FakeBackend:
    """Models the IB position book + an order book that can leave orders resting."""

    def __init__(self):
        self.positions = {}  # symbol -> shares
        self.open_orders = []  # working orders
        self.next_id = 1
        self.price = {"SOXL": 230.0, "SOXS": 4.00}
        self.price_500 = False  # simulate the 10:00-10:08 outage
        self.fill_buys = True  # whether marketable buys fill in-window
        self.fill_sells = True
        self.cancelled = []
        self.history = {"SOXL": [{"close": 229.5}], "SOXS": [{"close": 3.99}]}

    def limit(self, p):
        sym, act, qty = p["symbol"], p["action"], p["quantity"]
        oid = self.next_id
        self.next_id += 1
        fills = (act == "BUY" and self.fill_buys) or (act == "SELL" and self.fill_sells)
        if fills:
            self.positions[sym] = self.positions.get(sym, 0) + (qty if act == "BUY" else -qty)
            return {
                "orderId": oid,
                "filled": qty,
                "avgFillPrice": p["limit_price"],
                "status": "Filled",
            }
        # didn't fill -> stays working (an orphan, unless the algo cancels it)
        self.open_orders.append(
            {"orderId": oid, "symbol": sym, "action": act, "quantity": qty, "status": "Submitted"}
        )
        return {"orderId": oid, "filled": 0, "avgFillPrice": 0.0, "status": "Submitted"}

    def cancel(self, oid):
        self.open_orders = [o for o in self.open_orders if o["orderId"] != oid]
        self.cancelled.append(oid)
        return {"orderId": oid, "cancelled": True}


def patch(a, be):
    async def _get(path, params=None):
        if path.startswith("/market/price/"):
            if be.price_500:
                return None  # mirrors backend 500 -> _get returns None
            sym = path.rsplit("/", 1)[1]
            return {"success": True, "data": {"symbol": sym, "price": be.price[sym]}}
        if path.startswith("/market/history/"):
            sym = path.rsplit("/", 1)[1]
            return {"success": True, "data": be.history[sym]}
        if path == "/positions/":
            return {
                "success": True,
                "data": [
                    {"symbol": s, "position": p, "avgCost": be.price[s]}
                    for s, p in be.positions.items()
                    if p
                ],
            }
        if path == "/orders/open":
            return {"success": True, "data": list(be.open_orders)}
        return None

    async def _post(path, payload):
        if path == "/orders/limit":
            return {"success": True, "data": be.limit(payload)}
        if path.startswith("/orders/cancel/"):
            return {"success": True, "data": be.cancel(int(path.rsplit("/", 1)[1]))}
        return None

    a._get = _get
    a._post = _post


def make():
    a = algo.SoxlSoxsMomentumAlgo()
    be = FakeBackend()
    patch(a, be)
    return a, be


PASS = True


def check(name, cond):
    global PASS
    print(("PASS" if cond else "FAIL"), "-", name)
    PASS = PASS and cond


async def main():
    # ---- 1. cancel-replace: unfilled SELL must be cancelled, not left resting ----
    a, be = make()
    be.fill_sells = False
    h = algo.Holding("SOXL", 4, 230.0)
    flat = await a._exit(h, "regime-flip", "EXT")
    check("unfilled exit reports not-flat", flat is False)
    check("unfilled SELL was cancelled (no resting orphan)", len(be.open_orders) == 0)
    check("exactly one cancel issued", len(be.cancelled) == 1)

    # ---- 2. hard cap: entry only tops up to target, even if a stale long exists ----
    a, be = make()
    be.positions["SOXL"] = 4  # already hold the full $1k target (~4 @ 230)
    await a._enter("SOXL", "EXT")
    check("no add when already at target size", be.positions["SOXL"] == 4)

    a, be = make()
    be.positions["SOXL"] = 2  # half-sized -> should top up to 4, not buy 4 more
    await a._enter("SOXL", "EXT")
    check("tops up to cap, not beyond (2 -> 4, not 6)", be.positions["SOXL"] == 4)

    # ---- 3. fail-safe pricing during a /market/price outage ----
    a, be = make()
    await a._price("SOXL")  # prime the last-good cache
    be.price_500 = True
    px = await a._price("SOXL")
    check("price falls back to bar close during 500", px == 229.5)
    be.history["SOXL"] = []  # now history empty too -> use last good
    px2 = await a._price("SOXL")
    check("price falls back to last-good when history empty", px2 == 229.5)
    breached = await a._stop_breached(algo.Holding("SOXL", 4, 230.0))
    check("stop stays verifiable through outage (not blindly False-on-None)", breached is False)
    # and a real breach is still caught via the fallback price
    breached2 = await a._stop_breached(algo.Holding("SOXL", 4, 250.0))
    check("stop fires on breach using fallback price", breached2 is True)

    print("\nRESULT:", "ALL PASS" if PASS else "FAILURES")
    sys.exit(0 if PASS else 1)


asyncio.run(main())
