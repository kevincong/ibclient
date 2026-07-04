"""ETF pairs statistical-arbitrage algo.

The classic market-neutral desk strategy: Gatev, Goetzmann & Rouwenhorst's
pairs trading (RFS 2006 — up to ~11% annualized excess on the distance rule)
executed the way Avellaneda & Lee (2010) formalized it — trade the z-score of
a hedged spread between two cointegrated instruments. Long the cheap leg,
short the rich leg, collect the reconvergence; being long-short, it carries
almost no market direction.

Per pair (default XLK:QQQ and EWA:EWC), computed on daily closes:
  * rolling OLS hedge ratio beta of log(A) on log(B) over LOOKBACK_DAYS
  * spread_t = log(A_t) - beta * log(B_t); z = (spread - mean) / stdev
  * ENTER when |z| >= ENTRY_Z: sell the rich leg / buy the cheap leg, equal
    dollars per leg (GGR's $1-vs-$1 convention)
  * EXIT on convergence (|z| <= EXIT_Z), a structural-break stop
    (|z| >= STOP_Z — "cointegrated until it isn't" is how pairs desks die),
    a dollar stop on the combined legs, or a time stop (GGR found most
    convergence inside a few weeks; a spread still wide after MAX_HOLD_DAYS
    has probably broken)

Requirements: a margin account that can short the B-side ETFs (all defaults
are easy borrows). Holds span days, so this algo does NOT flatten at the
close — positions ride overnight by design and are re-adopted on restart.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP.

Run (backend must be up):
    python backend/algo/pairs_stat_arb_algo.py
"""

import asyncio
import math
import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Optional

from algo_common import BACKEND_URL, BackendClient, make_logger, now_ny

# Pairs as A:B, comma-separated. Same-industry / same-index ETFs whose spread
# has a reason to mean-revert: XLK vs QQQ (tech sector vs Nasdaq-100), EWA vs
# EWC (the commodity-economy pair from the cointegration literature).
PAIRS: list[tuple[str, str]] = [
    (a.strip().upper(), b.strip().upper())
    for spec in os.environ.get("PAIR_SYMBOLS", "XLK:QQQ,EWA:EWC").split(",")
    if ":" in spec
    for a, b in [spec.split(":", 1)]
]

# Cadence / session. The signal is daily-close mean reversion, so it only
# needs occasional looks — but exits are checked every cycle while a pair is
# open (a z-stop that waits an hour isn't a stop).
CYCLE_SECONDS = 300
RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)
ENTRY_START = time(10, 0)    # let the open settle before trusting the spread
ENTRY_END = time(15, 30)

# Signal
LOOKBACK_DAYS = 90           # rolling window for beta / mean / stdev
MIN_DAYS = 60                # minimum aligned history to trade a pair
ENTRY_Z = 2.0                # GGR's two-sigma divergence trigger
EXIT_Z = 0.5                 # converged: take the reconvergence, don't demand zero
STOP_Z = 3.5                 # structural break — the relationship, not the entry, was wrong
MAX_HOLD_DAYS = 15

# Sizing / risk
LEG_NOTIONAL = float(os.environ.get("PAIR_NOTIONAL", "1000"))  # per leg, per pair
PAIR_STOP_DOLLARS = -60.0    # combined-leg unrealized stop (~3% of pair notional)
COOLDOWN_HOURS = 12          # after any exit, let the spread establish a new regime

# Execution
QUOTE_BUFFER_PCT = 0.0005
LIMIT_SLIPPAGE_PCT = 0.002
MAX_SPREAD_PCT = 0.0015      # per leg; wide books make the hedge legs slip apart

log = make_logger("pairs_stat_arb")


@dataclass
class SpreadStats:
    beta: float
    z: float
    price_a: float
    price_b: float


@dataclass
class OpenPair:
    sym_a: str
    sym_b: str
    direction: str            # "short_a" (A rich) or "long_a" (A cheap)
    shares_a: int
    shares_b: int
    entry_z: float
    entry_time: datetime


class PairsStatArbAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log)
        self.open_pairs: dict[tuple[str, str], OpenPair] = {}
        self.cooldowns: dict[tuple[str, str], datetime] = {}
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- signal ---

    async def _daily_closes(self, symbol: str) -> dict[str, float]:
        bars = await self.backend.history(symbol, "1 day", "6 M", use_rth=True)
        return {
            str(b["date"])[:10]: float(b["close"])
            for b in bars if b.get("close") and b["close"] > 0
        }

    async def _spread_stats(self, sym_a: str, sym_b: str) -> Optional[SpreadStats]:
        closes_a = await self._daily_closes(sym_a)
        closes_b = await self._daily_closes(sym_b)
        days = sorted(set(closes_a) & set(closes_b))[-LOOKBACK_DAYS:]
        if len(days) < MIN_DAYS:
            return None
        ys = [math.log(closes_a[d]) for d in days]  # log A
        xs = [math.log(closes_b[d]) for d in days]  # log B

        n = len(days)
        mean_x = sum(xs) / n
        mean_y = sum(ys) / n
        var_x = sum((x - mean_x) ** 2 for x in xs)
        if var_x <= 0:
            return None
        beta = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / var_x

        spreads = [y - beta * x for x, y in zip(xs, ys)]
        mean_s = sum(spreads) / n
        std_s = math.sqrt(sum((s - mean_s) ** 2 for s in spreads) / n)
        if std_s <= 0:
            return None
        return SpreadStats(
            beta=beta,
            z=(spreads[-1] - mean_s) / std_s,
            price_a=closes_a[days[-1]],
            price_b=closes_b[days[-1]],
        )

    # --- execution ---

    async def _marketable_leg(self, symbol: str, action: str, shares: int,
                              gate_spread: bool) -> int:
        """One leg at a marketable limit; returns shares filled (0 on skip/miss).
        Entries gate on spread; exits never do (getting flat beats price)."""
        quote = await self.backend.quote(symbol)
        if not quote:
            return 0
        spread = quote.get("spread_pct")
        if gate_spread and spread is not None and spread > MAX_SPREAD_PCT:
            log(f"[{symbol}] leg skipped: spread {spread*100:.2f}% > {MAX_SPREAD_PCT*100:.2f}%")
            return 0
        ref = quote.get("ask") if action == "BUY" else quote.get("bid")
        buffer = QUOTE_BUFFER_PCT if ref else LIMIT_SLIPPAGE_PCT
        ref = ref or quote.get("last")
        if not ref:
            return 0
        sign = 1 if action == "BUY" else -1
        limit_price = round(ref * (1 + sign * buffer), 2)
        result = await self.backend.place_limit(symbol, action, shares, limit_price)
        filled = int(result.get("filled") or 0) if result else 0
        if result and filled < shares:
            await self.backend.cancel(result.get("orderId"))  # never leave a resting orphan
        return filled

    async def _try_enter(self, sym_a: str, sym_b: str) -> None:
        stats = await self._spread_stats(sym_a, sym_b)
        if stats is None or abs(stats.z) < ENTRY_Z or abs(stats.z) >= STOP_Z:
            return  # no divergence, or already past the break level — stale trade

        if stats.z > 0:  # A rich vs B: short A, long B
            direction, action_a, action_b = "short_a", "SELL", "BUY"
        else:            # A cheap vs B: long A, short B
            direction, action_a, action_b = "long_a", "BUY", "SELL"
        shares_a = int(LEG_NOTIONAL // stats.price_a)
        shares_b = int(LEG_NOTIONAL // stats.price_b)
        if shares_a < 1 or shares_b < 1:
            return

        log(
            f"[{sym_a}/{sym_b}] divergence z={stats.z:+.2f} beta={stats.beta:.2f}: "
            f"{action_a} {shares_a} {sym_a} / {action_b} {shares_b} {sym_b}"
        )
        filled_a = await self._marketable_leg(sym_a, action_a, shares_a, gate_spread=True)
        if filled_a <= 0:
            return
        filled_b = await self._marketable_leg(sym_b, action_b, shares_b, gate_spread=True)
        if filled_b <= 0:
            # Never sit one-legged — that's an outright directional bet, not a
            # pair. Unwind leg A immediately at a marketable limit.
            log(f"[{sym_a}/{sym_b}] leg B missed; unwinding leg A")
            unwind = "SELL" if action_a == "BUY" else "BUY"
            await self._marketable_leg(sym_a, unwind, filled_a, gate_spread=False)
            return

        self.open_pairs[(sym_a, sym_b)] = OpenPair(
            sym_a=sym_a, sym_b=sym_b, direction=direction,
            shares_a=filled_a, shares_b=filled_b,
            entry_z=stats.z, entry_time=now_ny(),
        )
        log(f"[{sym_a}/{sym_b}] pair open ({direction}) {filled_a}/{filled_b} shares")

    async def _close_pair(self, pair: OpenPair, reason: str) -> None:
        key = (pair.sym_a, pair.sym_b)
        action_a = "BUY" if pair.direction == "short_a" else "SELL"
        action_b = "SELL" if pair.direction == "short_a" else "BUY"
        filled_a = await self._marketable_leg(pair.sym_a, action_a, pair.shares_a,
                                              gate_spread=False)
        filled_b = await self._marketable_leg(pair.sym_b, action_b, pair.shares_b,
                                              gate_spread=False)
        pair.shares_a -= filled_a
        pair.shares_b -= filled_b
        if pair.shares_a > 0 or pair.shares_b > 0:
            log(
                f"[{pair.sym_a}/{pair.sym_b}] {reason} exit incomplete "
                f"(remaining {pair.shares_a}/{pair.shares_b}); retrying next cycle"
            )
            return
        log(f"[{pair.sym_a}/{pair.sym_b}] pair closed ({reason})")
        self.open_pairs.pop(key, None)
        self.cooldowns[key] = now_ny()

    # --- management ---

    def _pair_unrealized(self, pair: OpenPair, positions: dict[str, dict]) -> Optional[float]:
        total = 0.0
        for sym in (pair.sym_a, pair.sym_b):
            p = positions.get(sym)
            if p is None:
                return None
            pnl = p.get("unrealizedPNL")
            if pnl is None:
                held = float(p.get("position") or 0)
                market = float(p.get("marketPrice") or 0)
                cost = float(p.get("avgCost") or 0)
                if not market or not cost:
                    return None
                pnl = (market - cost) * held
            total += float(pnl)
        return total

    async def _monitor(self, positions: dict[str, dict]) -> None:
        for key, pair in list(self.open_pairs.items()):
            # A missing leg means a manual close or a rejected short got us
            # one-legged — unwind whatever is left rather than run naked.
            pos_a = float(positions.get(pair.sym_a, {}).get("position") or 0)
            pos_b = float(positions.get(pair.sym_b, {}).get("position") or 0)
            if pos_a == 0 or pos_b == 0:
                if pos_a == 0 and pos_b == 0:
                    log(f"[{pair.sym_a}/{pair.sym_b}] both legs gone (closed externally)")
                    self.open_pairs.pop(key, None)
                    self.cooldowns[key] = now_ny()
                else:
                    pair.shares_a = int(abs(pos_a))
                    pair.shares_b = int(abs(pos_b))
                    await self._close_pair(pair, "one-legged")
                continue

            unrealized = self._pair_unrealized(pair, positions)
            if unrealized is not None and unrealized <= PAIR_STOP_DOLLARS:
                await self._close_pair(pair, f"dollar-stop ({unrealized:+.2f})")
                continue

            stats = await self._spread_stats(pair.sym_a, pair.sym_b)
            if stats is not None:
                if abs(stats.z) <= EXIT_Z:
                    await self._close_pair(pair, f"converged (z={stats.z:+.2f})")
                    continue
                if abs(stats.z) >= STOP_Z:
                    await self._close_pair(pair, f"z-stop (z={stats.z:+.2f})")
                    continue
            if now_ny() - pair.entry_time >= timedelta(days=MAX_HOLD_DAYS):
                await self._close_pair(pair, "time-stop")

    # --- gating ---

    def _is_rth(self) -> bool:
        now = now_ny()
        return now.weekday() < 5 and RTH_OPEN <= now.time() < RTH_CLOSE

    def _entry_window(self) -> bool:
        t = now_ny().time()
        return ENTRY_START <= t < ENTRY_END

    def _in_cooldown(self, key: tuple[str, str]) -> bool:
        since = self.cooldowns.get(key)
        return since is not None and now_ny() < since + timedelta(hours=COOLDOWN_HOURS)

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt pairs whose two legs are still on the book with opposite
        signs, so a restart manages them instead of re-entering on top."""
        positions = await self.backend.positions()
        for sym_a, sym_b in PAIRS:
            pos_a = float(positions.get(sym_a, {}).get("position") or 0)
            pos_b = float(positions.get(sym_b, {}).get("position") or 0)
            if pos_a == 0 or pos_b == 0 or (pos_a > 0) == (pos_b > 0):
                continue
            direction = "short_a" if pos_a < 0 else "long_a"
            stats = await self._spread_stats(sym_a, sym_b)
            self.open_pairs[(sym_a, sym_b)] = OpenPair(
                sym_a=sym_a, sym_b=sym_b, direction=direction,
                shares_a=int(abs(pos_a)), shares_b=int(abs(pos_b)),
                entry_z=stats.z if stats else 0.0, entry_time=now_ny(),
            )
            log(f"[{sym_a}/{sym_b}] adopted open pair ({direction}) "
                f"{int(abs(pos_a))}/{int(abs(pos_b))} shares")

    # --- main loop ---

    async def _cycle(self) -> None:
        if not self._is_rth():
            return
        positions = await self.backend.positions()
        await self._monitor(positions)

        if not self._entry_window():
            return
        for sym_a, sym_b in PAIRS:
            key = (sym_a, sym_b)
            if key in self.open_pairs or self._in_cooldown(key):
                continue
            # Any outside position in either leg means this pair isn't ours
            # to trade — sizing on top of foreign inventory breaks the hedge.
            if float(positions.get(sym_a, {}).get("position") or 0) != 0:
                continue
            if float(positions.get(sym_b, {}).get("position") or 0) != 0:
                continue
            try:
                await self._try_enter(sym_a, sym_b)
            except Exception as e:
                log(f"[{sym_a}/{sym_b}] entry check error: {e}")

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | pairs="
            + ",".join(f"{a}:{b}" for a, b in PAIRS)
            + f" leg=${LEG_NOTIONAL:.0f} enter@|z|>={ENTRY_Z} exit@|z|<={EXIT_Z} "
            f"stop@|z|>={STOP_Z} time-stop={MAX_HOLD_DAYS}d"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    algo = PairsStatArbAlgo()

    async def runner():
        try:
            await algo.run()
        finally:
            await algo.close()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        log("stopping (keyboard interrupt)")


if __name__ == "__main__":
    main()
