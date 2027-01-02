#!/usr/bin/env python3
"""Paper fee probe: a few tagged round trips whose charged commissions are compared with the
fee model (app/core/orders/costs.py) at once. PAPER ONLY; it places real (paper) orders.

Usage (backend up, regular session):
  scripts/fee_probe.py --maker SYM_A --taker SYM_B [--shares 100] [--maker-wait 600] [--dry-run]

- ``--maker`` (a liquid $20-100 stock): BUY a limit at the bid and let it rest up to
  ``--maker-wait`` seconds, so the fill most likely ADDS liquidity (rebate on Tiered), cancel the
  rest, then SELL what filled with a marketable limit (removes).
- ``--taker`` (a liquid stock under $2.50, where IBKR prices venue fees differently): a
  marketable BUY, then a marketable SELL.

Guards, all checked before the first order: /health is paper_trading with a DU account, IB
connected, market data live, the session is RTH; each symbol is in its price band, not held by the
account, not owned by an algo, not in an algo's paper symbol set and not on the current
TOP_TRADE_RATE list (IB nets an account's shares, so an algo trading the same name would mix
with the probe). Every order carries ``X-Order-Ref: probe:tiered``. The probe ends flat: whatever
is still held of a probe symbol afterwards is closed.

Afterwards it waits for the commissions, prints each order's charged fee next to
``costs.order_cost`` under Tiered and Fixed with the fills' liquidity, and appends the fills'
execIds to backend/backtest/data/executions/excluded.json, so the scorecard never counts them.
Re-run after a pricing or trading-hours change (IBKR's 23x5 hours from 2026-12-06).
"""

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, os.path.join(ROOT, "backend", "algo"))
from backtest.redact import mask  # noqa: E402

from app.core.orders import costs  # noqa: E402

TAG = "probe:tiered"
MAKER_BAND = (20.0, 100.0)
TAKER_BAND = (0.5, 2.5)
CROSS = 0.003  # a marketable limit this far through the touch
EXCLUDED = os.path.join(ROOT, "backend", "backtest", "data", "executions", "excluded.json")


def check_health(h: dict) -> list[str]:
    """-> reasons not to trade (empty = go)."""
    bad = []
    if h.get("mode") != "paper_trading":
        bad.append(f"mode is {h.get('mode')!r}, not paper_trading")
    if not h.get("accounts") or not all(str(a).startswith("DU") for a in h["accounts"]):
        bad.append("account is not a paper (DU) account")
    if not h.get("ib_connected") or not h.get("ib_server_connected", True):
        bad.append("IB not connected")
    if not (h.get("market_data") or {}).get("live"):
        bad.append("market data not live")
    if h.get("session") != "RTH":
        bad.append(f"session is {h.get('session')}, not RTH")
    return bad


def check_symbol(
    sym: str,
    quote: dict | None,
    band: tuple[float, float],
    held: set[str],
    algo_symbols: set[str],
    scanner: set[str],
) -> list[str]:
    bad = []
    if sym in held:
        bad.append(f"{sym} is held by the account")
    if sym in algo_symbols:
        bad.append(f"{sym} is an algo's symbol (owned or in its paper set)")
    if sym in scanner:
        bad.append(f"{sym} is on the TOP_TRADE_RATE list (top trade rate may trade it)")
    bid, ask = (quote or {}).get("bid"), (quote or {}).get("ask")
    if not quote or not quote.get("live") or not bid or not ask or bid <= 0 or ask < bid:
        bad.append(f"{sym} has no live two-sided quote")
    elif not band[0] <= (bid + ask) / 2 <= band[1]:
        bad.append(f"{sym} mid {(bid + ask) / 2:.4f} is outside {band[0]:g}-{band[1]:g}")
    return bad


def algo_symbols(algos: list[dict]) -> set[str]:
    """Symbols an algo owns or is pinned to (its entry's ``symbols``, its run_env *_SYMBOLS lists)."""
    out: set[str] = set()
    for a in algos:
        out |= set((a.get("owned") or {}).keys()) | set(a.get("symbols") or [])
        for k, v in (a.get("run_env") or {}).items():
            if k.endswith(("SYMBOLS", "EXCLUDE", "UNIVERSE")) and isinstance(v, str):
                for part in v.replace("|", ",").replace(":", ",").split(","):
                    if part.strip():
                        out.add(part.strip().upper())
    return out


def compare(execs: list[dict]) -> list[dict]:
    """The probe's fills grouped by order: charged vs the model under both plans."""
    by_order: dict = defaultdict(list)
    for e in execs:
        by_order[e.get("orderId")].append(e)
    rows = []
    for oid, fills in by_order.items():
        charged = sum(float(f.get("commission") or 0) for f in fills)
        liq = sorted({f.get("liquidity") or "unknown" for f in fills})
        rows.append(
            {
                "order": oid,
                "symbol": fills[0]["symbol"],
                "side": fills[0]["side"],
                "shares": sum(abs(float(f["shares"])) for f in fills),
                "liquidity": "+".join(liq),
                "charged": round(charged, 4),
                "tiered": round(costs.order_cost(fills, "tiered"), 4),
                "fixed": round(costs.order_cost(fills, "fixed"), 4),
            }
        )
    return rows


def add_exclusions(path: str, execs: list[dict], day: str, what: str = "fee probe") -> int:
    """Append the probe's execIds (deduplicated) -> how many were new. Also used by smoke.py."""
    try:
        with open(path) as fh:
            rows = json.load(fh)
    except FileNotFoundError:
        rows = []
    seen = {r["execId"] for r in rows}
    new = [
        {
            "execId": e["execId"],
            "reason": f"{day} {what} ({e['symbol']} {e['side']} {e.get('liquidity') or '?'})",
        }
        for e in execs
        if e["execId"] not in seen
    ]
    if new:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            fh.write("[\n" + ",\n".join(" " + json.dumps(r) for r in rows + new) + "\n]\n")
        os.replace(tmp, path)
    return len(new)


def cross(price: float, action: str) -> float:
    return price * (1 + CROSS) if action == "BUY" else price * (1 - CROSS)


async def maker_leg(c, sym: str, shares: int, wait: float, log) -> None:
    q = await c.quote(sym)
    placed = await c.place_limit(sym, "BUY", shares, q["bid"], wait_fill=False)
    if not placed:
        log(f"{sym}: BUY at the bid refused")
        return
    oid, filled = placed.get("orderId"), 0
    log(f"{sym}: BUY {shares} @ {q['bid']} resting (order {oid}), up to {wait:.0f} s")
    loop = asyncio.get_running_loop()
    end = loop.time() + wait
    while loop.time() < end:
        st = await c.order_status(oid) or {}
        filled = int(st.get("filled") or 0)
        if filled >= shares or st.get("status") in ("Cancelled", "ApiCancelled", "Inactive"):
            break
        await asyncio.sleep(2)
    filled, _ = await c._cancel_remainder(oid, filled, None)
    log(f"{sym}: maker BUY filled {filled}")
    if filled:
        q = await c.quote(sym)
        res = await c.fill_limit(sym, "SELL", filled, cross(q["bid"], "SELL"))
        log(f"{sym}: SELL {filled} marketable -> filled {(res or {}).get('filled')}")


async def taker_leg(c, sym: str, shares: int, log) -> None:
    q = await c.quote(sym)
    res = await c.fill_limit(sym, "BUY", shares, cross(q["ask"], "BUY"))
    filled = int((res or {}).get("filled") or 0)
    log(f"{sym}: BUY {shares} marketable -> filled {filled}")
    if filled:
        q = await c.quote(sym)
        res = await c.fill_limit(sym, "SELL", filled, cross(q["bid"], "SELL"))
        log(f"{sym}: SELL {filled} marketable -> filled {(res or {}).get('filled')}")


SETTLE_S, SETTLE_STEP_S = 10.0, 2.0  # how long /positions/ may lag the last fill


async def _held(c, sym: str, settle: float = SETTLE_S) -> float:
    """The position in ``sym`` once it has had ``settle`` seconds to catch up: /positions/
    follows IB's portfolio updates, which lag the fills (2026-11-30: read 1 s after the last
    T sell it still showed +100, and a close found nothing to close)."""
    waited = 0.0
    while True:
        pos = (await c.positions_or_none() or {}).get(sym) or {}
        held = float(pos.get("position") or 0)
        if not held or waited >= settle:
            return held
        await asyncio.sleep(SETTLE_STEP_S)
        waited += SETTLE_STEP_S


async def end_flat(c, symbols: list[str], log, settle: float = SETTLE_S) -> list[str]:
    """Close whatever the account still holds of a probe symbol -> symbols not flat."""
    left = []
    for sym in symbols:
        held = await _held(c, sym, settle)
        if held:
            log(f"{sym}: {held:g} still held after {settle:g} s, closing")
            await c.close_symbol(sym)
            if await _held(c, sym, settle):
                left.append(sym)
    return left


async def probe_fills(c, symbols: list[str], tries: int = 30) -> list[dict]:
    """Today's probe fills, once every one carries its commission (IB reports it late)."""
    fills: list[dict] = []
    for _ in range(tries):
        fills = [
            e
            for e in await c.executions() or []
            if e.get("orderRef") == TAG and e.get("symbol") in symbols
        ]
        if fills and all(e.get("commission") is not None for e in fills):
            break
        await asyncio.sleep(2)
    return fills


async def main_async(args) -> int:
    from utils import BackendClient

    def log(msg: str) -> None:
        print(mask(msg), flush=True)

    c = BackendClient(log, base_url=args.backend)
    c.headers = {"X-Order-Ref": TAG}  # a probe tag, not algo:<key>: no ledger, never adopted
    try:
        health = (await c.http.get("/health")).json()
        bad = check_health(health)
        algos = ((await c.get("/algos/")) or {}).get("data") or []
        taken = algo_symbols(algos)
        held = set((await c.positions_or_none() or {}).keys())
        scan = ((await c.get("/watchlist/top-trade-rate")) or {}).get("data") or {}
        scanner = {str(s).upper() for s in scan.get("symbols") or []}
        for sym, band in ((args.maker, MAKER_BAND), (args.taker, TAKER_BAND)):
            if sym:
                bad += check_symbol(sym, await c.quote(sym), band, held, taken, scanner)
        if bad:
            for b in bad:
                log(f"REFUSED: {b}")
            return 2
        if args.dry_run:
            log("dry run: all guards pass, no orders placed")
            return 0
        symbols = [s for s in (args.maker, args.taker) if s]
        try:
            if args.maker:
                await maker_leg(c, args.maker, args.shares, args.maker_wait, log)
            if args.taker:
                await taker_leg(c, args.taker, args.shares, log)
        finally:
            left = await end_flat(c, symbols, log)
        fills = await probe_fills(c, symbols)
        day = datetime.now().astimezone().strftime("%Y-%m-%d")
        n = add_exclusions(args.excluded, fills, day)
        log(f"{len(fills)} probe fills, {n} execIds added to excluded.json")
        log("order     symbol side shares liquidity      charged  tiered   fixed")
        for r in compare(fills):
            log(
                f"{r['order']!s:9} {r['symbol']:6} {r['side']:4} {r['shares']:6g} "
                f"{r['liquidity']:14} {r['charged']:7.4f} {r['tiered']:7.4f} {r['fixed']:7.4f}"
            )
        if left:
            log(f"NOT FLAT: {', '.join(left)}: close by hand")
            return 1
        return 0
    finally:
        await c.aclose()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--maker", type=str.upper, help="liquid $20-100 stock (resting BUY)")
    ap.add_argument("--taker", type=str.upper, help="liquid stock under $2.50 (round trip)")
    ap.add_argument("--shares", type=int, default=100)
    ap.add_argument("--maker-wait", type=float, default=600.0)
    ap.add_argument("--backend", default=os.environ.get("BACKEND_URL", "http://localhost:8000"))
    ap.add_argument("--excluded", default=EXCLUDED, help=argparse.SUPPRESS)
    ap.add_argument("--dry-run", action="store_true", help="check the guards only")
    args = ap.parse_args()
    if not (args.maker or args.taker):
        ap.error("give --maker and / or --taker")
    if not 1 <= args.shares <= 500:
        ap.error("--shares must be 1-500")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
