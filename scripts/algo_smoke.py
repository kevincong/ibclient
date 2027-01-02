#!/usr/bin/env python3
"""Smoke test of the algos' restarts and closes with real paper orders: the algos' own classes, in this
process, against the running backend, in a stock somebody also holds by hand. IB nets an account's shares
by symbol, so that is where an algo can sell what isn't its own or leave a stop working on nothing.

Usage: scripts/algo_smoke.py SYMBOL [--backend URL]

PAPER ONLY, regular hours. It refuses unless /health is a paper account with live data, and SYMBOL is
$5-100, not held, without a working order and no algo's. 49 orders of 1 to 3 shares, of which 30 fill at $1
of (paper) commission each, in a few minutes. It ends flat with no order left, whatever failed, and its fills are left
out of the scorecard. The running algos aren't touched: these have tags and ledgers of their own.
Announce it first: the orders show in TWS.

Take a stock that wasn't traded today: only then does TWS's position list lag behind the first fills, by up to
two seconds, and the closes have to cope with that (2026-12-24: a second run in the same stock never saw it).

What it checks:
- ORB, gap continuation (long and short) and top trade rate: a restart takes over its own shares and its
  own stop, not the one placed by hand; its close leaves the shares and the stop placed by hand; its next
  start adopts nothing.
- ORB, stopped out while others still hold the stock: its end-of-day close sells nothing.
- VWAP, started while the backend can't be reached, waits, then keeps its working stop; it takes over a short
  and moves its stop, one working at a time. News keeps its working trail.
  Its three-session rule places one stop that works outside regular hours, keeps it through a restart and sells
  its own shares only.
- Order flow: a restart cancels its stop and sells the leftover; what was closed by hand isn't sold again.
- SOXL/SOXS: a start cancels its own old order, not one placed by hand, and keeps its working stop.
- Close on the dashboard (no share count) still closes everything.
With private algos in place of the shipped ones it tests those, without the two rules they dropped (gap
continuation's longs, the news trail).

Exit status 1 on any FAIL. The output is masked. ``tests/scripts/test_algo_smoke_script.py`` runs all of it on a
fake IB behind the real backend.
"""

import argparse
import asyncio
import importlib
import os
import sys
import tempfile
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend" / "algo"), str(ROOT / "scripts")]

import httpx  # noqa: E402
from backtest.redact import mask  # noqa: E402
from fee_probe import EXCLUDED, add_exclusions  # noqa: E402
from paper_checks import Report, flat, refusal  # noqa: E402

from app.core.paths import PRIVATE_ALGOS  # noqa: E402
from app.core.private_algos import REGISTRY  # noqa: E402
from utils import BackendClient, now_ny, run_logger, runtime  # noqa: E402

# With only private algos running, those are tested, not the shipped ones
PRIVATE = REGISTRY.only
if PRIVATE:
    sys.path.append(str(PRIVATE_ALGOS))
    entries = {e["key"]: e for e in REGISTRY.entries}
    gap, news, orb, soxl, ttr, ofi, vwap = (
        importlib.import_module(Path(entries[key]["script"]).stem)
        for key in (
            "gap_continuation",
            "news_sentiment",
            "orb",
            "soxl_soxs",
            "top_trade_rate",
            "order_flow_imbalance",
            "vwap_reversion",
        )
    )
else:
    import gap_continuation_algo as gap
    import news_algo as news
    import opening_range_breakout_algo as orb
    import soxl_after_fall_algo as soxl
    import top_trade_rate_algo as ttr
    import turn_day_algo as ofi
    import vwap_breakout_algo as vwap

MINE, BY_HAND = 3, 2
MANUAL = "manual:smoke"
WORKING = ("PendingSubmit", "PreSubmitted", "Submitted")
CLASSES = {
    orb: "OpeningRangeBreakoutAlgo",
    gap: "GapContinuationAlgo",
    ttr: "TopTradeRateAlgo",
    vwap: "VwapReversionAlgo",
    news: "NewsSentimentAlgo",
    ofi: "TurnDayAlgo",
    soxl: "SoxlSoxsMomentumAlgo",
}
if PRIVATE:
    CLASSES = {
        sys.modules[Path(e["script"]).stem]: e["class"]
        for e in entries.values()
        if Path(e["script"]).stem in {m.__name__ for m in CLASSES}
    }


def say(line: str) -> None:
    print(mask(f"      {line}"), flush=True)


class Line(httpx.AsyncBaseTransport):
    """The way to the backend, which a check can cut."""

    def __init__(self, cut: asyncio.Event, inner: httpx.AsyncBaseTransport | None = None) -> None:
        self.cut, self.inner = cut, inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.cut.is_set():
            raise httpx.ConnectError("cut by the smoke test")
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


class Smoke:
    """``connect(owner)``: a client of the backend for one owner's orders, over a ``Line`` on ``cut``.
    ``meanwhile`` runs while the line is cut (a test lets the backend reconnect there)."""

    pause = 0.5  # seconds between two looks at the account

    def __init__(
        self,
        report: Report,
        connect: Callable[[str | None], BackendClient],
        cut: asyncio.Event,
        symbol: str,
        meanwhile: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.report, self.connect, self.cut, self.symbol = report, connect, cut, symbol
        self.meanwhile = meanwhile
        self.hand = connect(None)
        self.hand.headers = {"X-Order-Ref": MANUAL}
        soxl.DISASTER_STOP_PCT = 0.06
        setattr(soxl, "SYMBOL" if PRIVATE else "LONG_SYMBOL", symbol)
        for module in CLASSES:
            module.log = say
            if hasattr(module, "SYMBOLS"):
                module.SYMBOLS = [symbol]

    # --- the account ---

    async def held(self, expected: int) -> int:
        """The account's shares, once they are ``expected`` or after ten seconds."""
        for _ in range(20):
            rows = await self.hand.positions_or_none() or {}
            shares = int((rows.get(self.symbol) or {}).get("position") or 0)
            if shares == expected:
                break
            await asyncio.sleep(self.pause)
        return shares

    async def orders(self, owner: str | None = None) -> list[int]:
        """The orders working on the stock, of one owner or of all."""
        return sorted(
            o["orderId"]
            for o in await self.hand.open_orders_answered()
            if o["symbol"] == self.symbol
            and o["status"] in WORKING
            and owner in (None, o.get("orderRef"))
        )

    async def traded(self) -> float:
        rows = await self.hand.executions() or []
        return sum(e["shares"] for e in rows if e["symbol"] == self.symbol)

    async def price(self) -> dict:
        return await self.hand.quote(self.symbol) or {}

    # --- what the checks are made of ---

    async def buy_by_hand(self, side: int) -> int | None:
        """``BY_HAND`` shares (``side`` -1: sold short) and a stop 5% away."""
        quote = await self.price()
        limit = quote["ask"] * 1.002 if side > 0 else quote["bid"] * 0.998
        actions = ("BUY", "SELL") if side > 0 else ("SELL", "BUY")
        got = await self.hand.fill_limit(self.symbol, actions[0], BY_HAND, round(limit, 2)) or {}
        level = round(quote["last"] * (1 - side * 0.05), 2)
        stop = await self.hand.place_stop(self.symbol, BY_HAND, level, actions[1])
        done = got.get("filled") == BY_HAND and stop is not None
        self.report(done, f"by hand: {actions[0]} {BY_HAND} and a stop", f"stop {stop}")
        return stop

    def new(self, module: Any, key: str) -> Any:
        """The algo as a new process has it: what it owns comes from its ledger file."""
        algo = getattr(module, CLASSES[module])()
        algo.backend = self.connect(key)
        module.ORDER_REF = f"algo:{key}"
        return algo

    async def enter(self, module: Any, key: str, side: int = 1) -> int:
        """``MINE`` shares with their stop, bought as the algo buys them; returns the stop's id."""
        algo, quote = self.new(module, key), await self.price()
        limit = quote["ask"] * 1.002 if side > 0 else quote["bid"] * 0.998
        got = await algo.backend.enter_with_stop(
            self.symbol,
            "BUY" if side > 0 else "SELL",
            MINE,
            round(limit, 2),
            round(quote["last"] * (1 - side * 0.04), 2),
            {"oca_type": 3} if module is gap else None,
        )
        await algo.backend.aclose()
        if not got or got["filled"] != MINE or not got["stopOrderId"]:
            raise RuntimeError(f"{key}: the entry didn't go through ({got})")
        return got["stopOrderId"]

    async def start(self, module: Any, key: str) -> tuple[Any, Any]:
        """A restart of the algo: (the algo, the position it took over or None)."""
        algo = self.new(module, key)
        reconcile = getattr(algo, "_reconcile", None) or algo._reconcile_existing_positions
        await reconcile()
        return algo, self.position(algo)

    def position(self, algo: Any) -> Any:
        book = algo.active if hasattr(algo, "active") else algo.active_positions
        return book.get(self.symbol)

    async def close_by_hand(self, what: str) -> None:
        sent = await self.hand.close_symbol(self.symbol)
        shares, orders = await self.held(0), await self.orders()
        done = sent and shares == 0 and not orders
        self.report(
            done, f"Close on the dashboard closes {what}", f"{shares} shares, orders {orders}"
        )

    # --- the checks ---

    async def restart_and_close(self, module: Any, key: str, side: int, by_hand: int) -> None:
        stop = await self.enter(module, key, side)
        await self.held(side * (BY_HAND + MINE))
        algo, pos = await self.start(module, key)
        took = pos and (pos.shares, getattr(pos, "stop_id", None) or pos.hard_stop_id)
        own = await self.orders(f"algo:{key}")
        self.report(
            took == (MINE, stop) and own == [stop],
            f"{key}: a restart takes over its shares and its stop",
            f"took {took}, its stop {stop}, by hand {by_hand}, its orders {own}",
        )
        await algo.flatten_owned()
        shares, orders = await self.held(side * BY_HAND), await self.orders()
        self.report(
            shares == side * BY_HAND and orders == [by_hand],
            f"{key}: its close leaves what was bought and placed by hand",
            f"{shares} shares, orders {orders}",
        )
        owns = await runtime.still_held(algo)
        await algo.backend.aclose()
        algo, pos = await self.start(module, key)
        orders = await self.orders()
        self.report(
            owns == {} and pos is None and orders == [by_hand],
            f"{key}: it owns nothing then, and its next start adopts nothing",
            f"owns {owns}, adopted {pos}, orders {orders}",
        )
        await algo.backend.aclose()

    async def outage(self, by_hand: int) -> None:
        """ORB is stopped out while others hold the stock too. Then the backend can't be reached for a
        while, and VWAP is started in it."""
        stop = await self.enter(orb, "smoke-orb2")
        await self.held(BY_HAND + MINE)
        algo, pos = await self.start(orb, "smoke-orb2")
        await algo.backend.cancel_confirmed(stop, self.symbol, MINE)
        above = round((await self.price())["ask"] * 1.01, 2)  # past the market: it fills at once
        pos.hard_stop_id = await algo.backend.place_stop(self.symbol, MINE, above)
        shares = await self.held(BY_HAND)
        self.report(shares == BY_HAND, "orb: stopped out", f"{shares} shares")

        vwap_stop, others = await self.enter(vwap, "smoke-vwap"), BY_HAND + MINE
        await self.held(others)
        self.cut.set()
        waiting = self.new(vwap, "smoke-vwap")
        starting = asyncio.create_task(waiting._reconcile())
        await asyncio.sleep(self.pause * 10)
        waited = not starting.done() and not waiting.active
        if self.meanwhile:
            await self.meanwhile()
        self.cut.clear()

        before = await self.traded()
        await algo.flatten_owned()
        await asyncio.sleep(self.pause * 4)
        shares, more = await self.held(others), await self.traded() - before
        orders = await self.orders()
        self.report(
            shares == others and not more and orders == sorted([by_hand, vwap_stop]),
            "orb: its close sells nothing of the others' shares",
            f"{shares} shares, {more:g} more traded, orders {orders}",
        )
        await algo.backend.aclose()

        await asyncio.wait_for(starting, 60)
        pos, own = self.position(waiting), await self.orders("algo:smoke-vwap")
        self.report(
            waited and pos is not None and pos.hard_stop_id == vwap_stop and own == [vwap_stop],
            "vwap: started in an outage it waits, then keeps its working stop",
            f"waited {waited}, its stop {vwap_stop}, its orders {own}",
        )
        await self.sold(waiting, "vwap")

    async def sold(self, algo: Any, name: str) -> None:
        """Stop & flatten: everything of its own sold, its stop gone."""
        await algo.flatten_owned()
        owns = await runtime.still_held(algo)
        own = await self.orders(algo.backend.headers["X-Order-Ref"])
        self.report(owns == {} and not own, f"{name}: sold, its stop gone", f"{owns}, orders {own}")
        await algo.backend.aclose()

    async def vwap_short(self) -> None:
        """VWAP sells short too, and moves its stop at each look."""
        first = await self.enter(vwap, "smoke-vwap2", -1)
        await self.held(-MINE)
        algo, pos = await self.start(vwap, "smoke-vwap2")
        took = pos and (pos.side, pos.shares, pos.hard_stop_id)
        closer = round((await self.price())["last"] * 1.02, 2)
        if pos:
            await algo._move_stop(pos, closer)
        own = await self.orders("algo:smoke-vwap2")
        self.report(
            took == (-1, MINE, first)
            and own == [pos.hard_stop_id] != [first]
            and pos.stop_price == closer,
            "vwap: a restart takes over a short; its stop moves, one working at a time",
            f"took {took}, its stop {first}, then its orders {own} @ {closer}",
        )
        await self.sold(algo, "vwap's short")

    async def news_trail(self) -> None:
        stop = await self.enter(news, "smoke-news")
        await self.held(MINE)
        algo = self.new(news, "smoke-news")
        await algo.backend.cancel_confirmed(stop, self.symbol, MINE)
        trail = await algo.backend.place_trailing(self.symbol, MINE, 3.0)
        await algo.backend.aclose()
        algo, pos = await self.start(news, "smoke-news")
        own = await self.orders("algo:smoke-news")
        self.report(
            pos is not None and pos.broker_trail_id == trail and own == [trail],
            "news: a restart keeps its working trail",
            f"its trail {trail}, its orders {own}",
        )
        await self.sold(algo, "news")

    async def news_drift(self) -> None:
        """The news rule that holds three sessions: it buys without a bracket, so its stop is its own order."""
        news.ORDER_REF = "algo:smoke-drift"

        def start() -> Any:
            algo = getattr(news, CLASSES[news] if PRIVATE else "DriftNewsAlgo")()
            algo.backend = self.connect("smoke-drift")
            algo.path = os.path.join(run_logger.LOG_DIR, "smoke-drift.open.json")
            return algo

        algo, size = start(), news.TARGET_NOTIONAL
        news.TARGET_NOTIONAL = (await self.price())["ask"] * (MINE + 0.5)

        async def usual() -> float:
            return 1.0

        algo.backend.size_today = usual
        # the sale before this shows late, and the rule passes over a stock it reads as held
        await self.held(0)
        await algo._enter(self.symbol, f"{now_ny():%Y-%m-%d}", 0.0, "smoke test, not real news")
        news.TARGET_NOTIONAL = size
        await self.held(MINE)
        rows = await self.hand.open_orders_answered()
        own = [
            o for o in rows if o.get("orderRef") == "algo:smoke-drift" and o["status"] in WORKING
        ]
        kind = [(o["orderType"], o.get("tif"), o.get("outsideRth")) for o in own]
        self.report(
            kind == [("STP LMT", "GTC", True)],
            "news drift: a purchase gets one stop that works outside regular hours",
            f"{kind}",
        )
        await algo.backend.aclose()

        hand = await self.buy_by_hand(1)
        algo = start()
        await algo._reconcile()
        pos = algo.active.get(self.symbol)
        after = await self.orders("algo:smoke-drift")
        self.report(
            pos is not None and pos["shares"] == MINE and after == [o["orderId"] for o in own],
            "news drift: a restart keeps its shares and its one stop",
            f"took {pos and pos['shares']}, its orders {after}",
        )
        await algo.flatten_owned()
        shares = await self.held(BY_HAND)
        await algo._protect(force=True)  # what its next look does: no stop on the shares just sold
        await algo._monitor()
        orders = await self.orders()
        self.report(
            shares == BY_HAND and orders == [hand],
            "news drift: its sale leaves what was bought and placed by hand",
            f"{shares} shares, orders {orders}",
        )
        await algo.backend.aclose()
        await self.close_by_hand("what was bought beside it")

    async def order_flow(self) -> None:
        """Its turn rule: a short with its stop, then shares somebody else closed."""
        stop = await self.enter(ofi, "smoke-ofi", -1)
        await self.held(-MINE)
        algo, pos = await self.start(ofi, "smoke-ofi")
        took, own = pos and (pos.side, pos.shares), await self.orders("algo:smoke-ofi")
        self.report(
            took == (-1, MINE) and pos.stop_id == stop and own == [stop],
            "order flow: a restart takes over a short and keeps its working stop",
            f"took {took}, its stop {stop}, its orders {own}",
        )
        await self.sold(algo, "order flow's short")

        await self.enter(ofi, "smoke-ofi")
        await self.held(MINE)
        algo, pos = await self.start(ofi, "smoke-ofi")
        pos.entry_time -= timedelta(minutes=1)
        await self.close_by_hand("order flow's shares")
        before = await self.traded()
        await algo.flatten_owned()
        await asyncio.sleep(self.pause * 4)
        shares, more = await self.held(0), await self.traded() - before
        self.report(
            shares == 0 and not more and not algo.active,
            "order flow: what was closed by hand isn't sold again",
            f"{shares} shares, {more:g} more traded",
        )
        await algo.backend.aclose()

    async def soxl_start(self) -> None:
        algo = self.new(soxl, "smoke-soxl")
        far = round((await self.price())["last"] * 0.9, 2)
        placed = []
        for client in (self.hand, algo.backend):
            body = {"symbol": self.symbol, "action": "BUY", "quantity": 1, "limit_price": far}
            placed.append((await client.post("/orders/limit", body))["data"]["orderId"])
        named = () if PRIVATE else (self.symbol,)  # the private one trades SOXL only
        await algo._cancel_working_orders(*named)
        orders = await self.orders()
        self.report(
            orders == placed[:1],
            "soxl: a start cancels its own old order, not one placed by hand",
            f"by hand {placed[0]}, its own {placed[1]}, left {orders}",
        )
        await self.hand.cancel_confirmed(placed[0], self.symbol)

        quote = await self.price()
        limit = round(quote["ask"] * 1.002, 2)
        await algo.backend.fill_limit(self.symbol, "BUY", MINE, limit)
        await self.held(MINE)
        await algo._ensure_disaster_stop(soxl.Holding(*named, MINE, quote["ask"]))
        stop, again = algo._dstop, self.new(soxl, "smoke-soxl")
        owned = await again.backend.owned_positions_answered()
        await again._take_over_orders(*(() if PRIVATE else (owned,)))
        await again._ensure_disaster_stop(await again._current_holding())
        own = await self.orders("algo:smoke-soxl")
        self.report(
            stop is not None and again._dstop is not None and own == [stop["id"]],
            "soxl: a restart keeps its working stop",
            f"placed {stop and stop['id']}, its orders {own}",
        )
        await algo.backend.aclose()
        await self.sold(again, "soxl")

    async def run(self) -> None:
        stop = await self.buy_by_hand(1)
        for module, key in ((orb, "smoke-orb"), (gap, "smoke-gap"), (ttr, "smoke-ttr")):
            if not (PRIVATE and module is gap):  # the private one only sells short
                await self.restart_and_close(module, key, 1, stop)
        await self.outage(stop)
        await self.close_by_hand("a long")
        stop = await self.buy_by_hand(-1)
        await self.restart_and_close(gap, "smoke-gap2", -1, stop)
        await self.close_by_hand("a short")
        await self.vwap_short()
        if not PRIVATE:  # a rule the private news algo doesn't have
            await self.news_trail()
        await self.news_drift()
        await self.order_flow()
        await self.soxl_start()


async def smoke(smoke: Smoke) -> None:
    """All checks, then flat, whatever broke; the fills are left out of the scorecard."""
    try:
        await smoke.run()
    except Exception as e:
        smoke.report(False, "stopped", f"{type(e).__name__}: {e}")
    finally:
        smoke.cut.clear()
        await flat(smoke.report, smoke.hand, smoke.symbol)
        fills = [
            e
            for e in await smoke.hand.executions() or []
            if e["symbol"] == smoke.symbol
            and str(e.get("orderRef")).startswith((MANUAL, "algo:smoke-"))
        ]
        n = add_exclusions(EXCLUDED, fills, f"{now_ny():%Y-%m-%d}", "algo smoke test")
        say(f"{len(fills)} fills, {n} newly left out of the scorecard")


async def main() -> int:
    ap = argparse.ArgumentParser(description="PAPER ONLY: the algos' restarts and closes")
    ap.add_argument("symbol", metavar="SYMBOL", help="a $5-100 stock nobody holds or trades")
    ap.add_argument("--backend", default=os.environ.get("BACKEND_URL", "http://localhost:8000"))
    args = ap.parse_args()
    report, cut = Report(), asyncio.Event()

    def connect(owner: str | None) -> BackendClient:
        client = BackendClient(say, base_url=args.backend, owner=owner)
        client.http = httpx.AsyncClient(transport=Line(cut), base_url=args.backend, timeout=30)
        return client

    with tempfile.TemporaryDirectory() as folder:
        run_logger.LOG_DIR = folder  # ledgers and journals: not among the algos' own
        test = Smoke(report, connect, cut, args.symbol.upper())
        bad = await refusal(test.hand, test.symbol)
        if report(not bad, "paper orders allowed now", "; ".join(bad) or test.symbol):
            await smoke(test)
        await test.hand.aclose()
    print(f"{now_ny():%H:%M:%S} {'FAILED' if report.failed else 'OK'}")
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
