"""VWAP mean-reversion algo.

Counter-trend complement to the momentum algos: on deeply liquid index ETFs
(penny spreads, no single-name gap risk), buy statistically stretched dips
below the session VWAP and sell the snap-back toward it.

Signal, computed on today's 1-min RTH bars:
  * anchored (running) VWAP per bar, and the stdev sigma of each close's
    deviation from its running VWAP — a session-native yardstick for "stretched"
  * ENTER long when the last close sits ENTRY_SIGMA below VWAP AND a fast RSI
    confirms the dip is washed out (avoids catching a one-way sell-off midway)
  * EXIT at the reversion target just under VWAP (full reversion is rare — the
    last fraction of sigma is where reversions stall), on a broker stop
    STOP_SIGMA below entry, or on a time stop when the snap-back doesn't come

Mean reversion pays many small wins against occasional larger stops, so the
stop is real (placed at the broker), sizing is modest, entries skip the trendy
open/close hours, and a sigma floor keeps it from trading noise thinner than
the round-trip cost.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP, so it never
competes with the backend/UI for the market-data session.

Run (backend must be up):
    python backend/algo/vwap_reversion_algo.py
"""

import asyncio
import math
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

import run_logger


BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8000")

# Deep-liquidity index ETFs only: penny-wide books make the reversion edge
# collectable, and diversified underlyings avoid single-name news gaps.
SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get("VWAP_SYMBOLS", "SPY,QQQ").split(",")
    if s.strip()
]

# Cadence
CYCLE_SECONDS = 20

# Session windows (US Eastern). Entries skip the trendy first 30 minutes (dips
# there are usually momentum, not stretch) and the drift-prone final hour.
NY = ZoneInfo("America/New_York")
RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)
ENTRY_START = time(10, 0)
ENTRY_END = time(15, 0)
FLATTEN_AT = time(15, 55)

# Signal
MIN_BARS = 30                # need a meaningful VWAP/sigma before trading
ENTRY_SIGMA = 2.0            # last close must sit >= 2 sigma below running VWAP
TARGET_SIGMA_OFFSET = 0.25   # take profit at VWAP - 0.25 sigma (don't demand the full touch)
STOP_SIGMA = 2.5             # broker stop 2.5 sigma below entry — past ~-4.5 sigma
                             # total it's a trend day, not stretch; get out
RSI_PERIOD = 5               # fast RSI over 1-min closes
RSI_OVERSOLD = 25.0          # dip must be washed out, not just drifting
MIN_SIGMA_PCT = 0.0005       # sigma must be >= 0.05% of price or the round-trip
                             # cost eats the whole reversion

# Sizing / risk
TARGET_NOTIONAL = 1000.0
DAILY_LOSS_LIMIT = -30.0     # halt new entries once realized P&L is below this
COOLDOWN_MINUTES = 20        # per-symbol pause after any exit
MAX_HOLD_MINUTES = 60        # time stop: reversion that hasn't come isn't coming

# Execution
QUOTE_BUFFER_PCT = 0.0005    # cross the touch by 0.05% (books here are penny-wide)
LIMIT_SLIPPAGE_PCT = 0.002   # fallback buffer when no live bid/ask
MAX_SPREAD_PCT = 0.001       # skip entries when spread/mid > 0.1%

ENTRY_SETTLE_SECONDS = 15    # grace before treating a fresh fill as "gone"


def now_ny() -> datetime:
    return datetime.now(NY)


def log(msg: str) -> None:
    line = f"[{now_ny().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    run_logger.write_line("vwap_reversion", line)


def rsi(values: list[float], period: int) -> float:
    """Wilder's RSI over the close series. Returns 50 (neutral) if too short."""
    if len(values) <= period:
        return 50.0
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    seed = deltas[:period]
    avg_gain = sum(d for d in seed if d > 0) / period
    avg_loss = sum(-d for d in seed if d < 0) / period
    for d in deltas[period:]:
        gain = d if d > 0 else 0.0
        loss = -d if d < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


@dataclass
class VwapStats:
    vwap: float      # running VWAP at the last bar
    sigma: float     # stdev of close-vs-running-VWAP deviations
    last: float      # last close
    z: float         # (last - vwap) / sigma
    rsi: float


@dataclass
class ActivePosition:
    symbol: str
    shares: int
    entry_price: float
    target_price: float
    stop_price: float
    entry_time: datetime
    last_market_price: float = 0.0
    hard_stop_id: Optional[int] = None


class VwapReversionAlgo:
    def __init__(self) -> None:
        self.http = httpx.AsyncClient(base_url=BACKEND_URL, timeout=30.0)
        self.active: dict[str, ActivePosition] = {}
        self.cooldowns: dict[str, datetime] = {}
        self.daily_pnl: float = 0.0
        self._day: Optional[date] = None
        self._running = False

    async def close(self) -> None:
        await self.http.aclose()

    # --- backend HTTP ---

    async def _get(self, path: str, params: Optional[dict] = None) -> Optional[dict]:
        try:
            r = await self.http.get(path, params=params)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            log(f"GET {path} failed: {e}")
            return None

    async def _post(self, path: str, payload: Optional[dict] = None) -> Optional[dict]:
        try:
            r = await self.http.post(path, json=payload)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            log(f"POST {path} failed: {e}")
            return None

    async def _quote(self, symbol: str) -> Optional[dict]:
        data = await self._get(f"/market/quote/{symbol}")
        if data and data.get("success"):
            return data.get("data")
        return None

    async def _positions(self) -> dict[str, dict]:
        data = await self._get("/positions/")
        if not data or not data.get("success"):
            return {}
        return {p["symbol"]: p for p in data.get("data", [])}

    async def _place_limit(self, symbol: str, action: str, shares: int, limit_price: float) -> Optional[dict]:
        resp = await self._post("/orders/limit", {
            "symbol": symbol, "action": action, "quantity": shares,
            "limit_price": limit_price, "wait_fill": True,
        })
        return resp.get("data") if resp and resp.get("success") else None

    async def _place_stop(self, symbol: str, shares: int, stop_price: float) -> Optional[int]:
        resp = await self._post("/orders/stop", {
            "symbol": symbol, "action": "SELL", "quantity": shares, "stop_price": stop_price,
        })
        return resp["data"].get("orderId") if resp and resp.get("success") else None

    async def _cancel(self, order_id: Optional[int]) -> None:
        if order_id is None:
            return
        await self._post(f"/orders/cancel/{order_id}")

    # --- signal ---

    async def _stats(self, symbol: str) -> Optional[VwapStats]:
        data = await self._get(
            f"/market/history/{symbol}",
            params={"bar_size": "1 min", "duration": "1 D", "use_rth": "true"},
        )
        if not data or not data.get("success"):
            return None
        today = now_ny().strftime("%Y%m%d")
        bars = [
            b for b in data.get("data", [])
            if str(b.get("date", "")).replace("-", "")[:8] == today
            and b.get("close") and b.get("volume")
        ]
        if len(bars) < MIN_BARS:
            return None

        # Anchored VWAP per bar, and each close's deviation from it. Sigma of
        # those deviations is the session's own "how far is stretched" unit.
        cum_pv = 0.0
        cum_vol = 0.0
        deviations: list[float] = []
        vwap = 0.0
        for b in bars:
            typical = (b["high"] + b["low"] + b["close"]) / 3.0
            cum_pv += typical * b["volume"]
            cum_vol += b["volume"]
            vwap = cum_pv / cum_vol
            deviations.append(b["close"] - vwap)

        mean_dev = sum(deviations) / len(deviations)
        sigma = math.sqrt(sum((d - mean_dev) ** 2 for d in deviations) / len(deviations))
        if sigma <= 0:
            return None
        closes = [b["close"] for b in bars]
        last = closes[-1]
        return VwapStats(
            vwap=vwap,
            sigma=sigma,
            last=last,
            z=(last - vwap) / sigma,
            rsi=rsi(closes, RSI_PERIOD),
        )

    # --- gating ---

    def _is_rth(self) -> bool:
        now = now_ny()
        return now.weekday() < 5 and RTH_OPEN <= now.time() < RTH_CLOSE

    def _entry_window(self) -> bool:
        t = now_ny().time()
        return ENTRY_START <= t < ENTRY_END

    def _time_to_flatten(self) -> bool:
        t = now_ny().time()
        return FLATTEN_AT <= t < RTH_CLOSE

    def _in_cooldown(self, symbol: str) -> bool:
        since = self.cooldowns.get(symbol)
        return since is not None and now_ny() < since + timedelta(minutes=COOLDOWN_MINUTES)

    def _reset_day_if_needed(self) -> None:
        today = now_ny().date()
        if self._day != today:
            self._day = today
            self.daily_pnl = 0.0
            log("new session: daily P&L reset")

    # --- entries ---

    async def _try_enter(self, symbol: str) -> None:
        stats = await self._stats(symbol)
        if stats is None:
            return
        sigma_pct = stats.sigma / stats.last if stats.last else 0.0
        if sigma_pct < MIN_SIGMA_PCT:
            return  # session too quiet: reversion smaller than the round-trip cost
        if stats.z > -ENTRY_SIGMA or stats.rsi > RSI_OVERSOLD:
            return

        quote = await self._quote(symbol)
        spread = quote.get("spread_pct") if quote else None
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(f"[{symbol}] entry skipped: spread {spread*100:.2f}% > {MAX_SPREAD_PCT*100:.2f}%")
            return
        ask = quote.get("ask") if quote else None
        limit_price = round(
            ask * (1 + QUOTE_BUFFER_PCT) if ask else stats.last * (1 + LIMIT_SLIPPAGE_PCT), 2
        )
        shares = int(TARGET_NOTIONAL // limit_price)
        if shares < 1:
            return

        target = round(stats.vwap - TARGET_SIGMA_OFFSET * stats.sigma, 2)
        stop = round(limit_price - STOP_SIGMA * stats.sigma, 2)
        if stop <= 0 or target <= limit_price:
            return  # already snapped back past the target while we quoted

        log(
            f"[{symbol}] dip entry: z={stats.z:.2f} rsi={stats.rsi:.0f} "
            f"BUY {shares} @ {limit_price:.2f} target {target:.2f} stop {stop:.2f}"
        )
        result = await self._place_limit(symbol, "BUY", shares, limit_price)
        if result is None:
            return
        filled = int(result.get("filled") or 0)
        if filled < shares:
            await self._cancel(result.get("orderId"))  # never leave a resting orphan
        if filled <= 0:
            log(f"[{symbol}] entry did not fill ({result.get('status')})")
            return

        fill_price = float(result.get("avgFillPrice") or limit_price)
        stop_id = await self._place_stop(symbol, filled, stop)
        log(f"[{symbol}] filled {filled} @ {fill_price:.2f} | stop @ {stop:.2f}")
        self.active[symbol] = ActivePosition(
            symbol=symbol,
            shares=filled,
            entry_price=fill_price,
            target_price=target,
            stop_price=stop,
            entry_time=now_ny(),
            last_market_price=fill_price,
            hard_stop_id=stop_id,
        )

    # --- exits / management ---

    async def _sell_position(self, pos: ActivePosition, reason: str) -> bool:
        """Cancel the protective stop, then sell at a bid-crossing limit.
        Cancel-then-place — a live SELL stop plus our SELL limit would over-sell."""
        await self._cancel(pos.hard_stop_id)
        pos.hard_stop_id = None

        quote = await self._quote(pos.symbol)
        bid = quote.get("bid") if quote else None
        ref = bid or pos.last_market_price or pos.entry_price
        limit_price = round(ref * (1 - (QUOTE_BUFFER_PCT if bid else LIMIT_SLIPPAGE_PCT)), 2)
        result = await self._place_limit(pos.symbol, "SELL", pos.shares, limit_price)
        filled = int(result.get("filled") or 0) if result else 0
        if result and filled < pos.shares:
            await self._cancel(result.get("orderId"))
        if filled < pos.shares:
            # Not flat: re-arm protection and let the next cycle retry the exit.
            log(f"[{pos.symbol}] {reason} exit partial/unfilled {filled}/{pos.shares}; re-arming stop")
            if filled > 0:
                pos.shares -= filled
            pos.hard_stop_id = await self._place_stop(pos.symbol, pos.shares, pos.stop_price)
            return False

        exit_price = float(result.get("avgFillPrice") or limit_price)
        realized = (exit_price - pos.entry_price) * pos.shares
        self.daily_pnl += realized
        self.cooldowns[pos.symbol] = now_ny()
        log(
            f"[{pos.symbol}] exited @ {exit_price:.2f} realized={realized:+.2f} "
            f"({reason}) | dailyPnL={self.daily_pnl:+.2f}"
        )
        self.active.pop(pos.symbol, None)
        return True

    async def _monitor(self) -> None:
        if not self.active:
            return
        positions = await self._positions()
        for symbol, pos in list(self.active.items()):
            port = positions.get(symbol)
            if port is None or (port.get("position") or 0) == 0:
                # Broker says flat: the stop (or a manual close) took us out.
                if (now_ny() - pos.entry_time).total_seconds() < ENTRY_SETTLE_SECONDS:
                    continue
                exit_price = pos.last_market_price or pos.entry_price
                realized = (exit_price - pos.entry_price) * pos.shares
                self.daily_pnl += realized
                self.cooldowns[symbol] = now_ny()
                log(f"[{symbol}] exited ~@ {exit_price:.2f} realized={realized:+.2f} (stop) "
                    f"| dailyPnL={self.daily_pnl:+.2f}")
                await self._cancel(pos.hard_stop_id)
                self.active.pop(symbol, None)
                continue

            market_price = float(port.get("marketPrice") or 0.0)
            if market_price > 0:
                pos.last_market_price = market_price

            if market_price >= pos.target_price > 0:
                await self._sell_position(pos, "target")
                continue
            age_min = (now_ny() - pos.entry_time).total_seconds() / 60.0
            if age_min >= MAX_HOLD_MINUTES:
                await self._sell_position(pos, "time-stop")

    async def _flatten_all(self) -> None:
        for pos in list(self.active.values()):
            await self._sell_position(pos, "eod-flatten")

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt existing long positions in our universe so a restart doesn't
        double-buy; ensure each has a protective stop and a sane target."""
        positions = await self._positions()
        for symbol, item in positions.items():
            if symbol not in SYMBOLS or (item.get("position") or 0) <= 0:
                continue
            shares = int(item["position"])
            entry = float(item.get("avgCost") or item.get("marketPrice") or 0.0)
            if entry <= 0:
                continue
            stats = await self._stats(symbol)
            target = (
                round(stats.vwap - TARGET_SIGMA_OFFSET * stats.sigma, 2)
                if stats else round(entry * 1.005, 2)
            )
            stop = (
                round(entry - STOP_SIGMA * stats.sigma, 2)
                if stats else round(entry * 0.995, 2)
            )
            stop_id = await self._place_stop(symbol, shares, stop) if stop > 0 else None
            self.active[symbol] = ActivePosition(
                symbol=symbol,
                shares=shares,
                entry_price=entry,
                target_price=target,
                stop_price=stop,
                entry_time=now_ny(),
                last_market_price=float(item.get("marketPrice") or entry),
                hard_stop_id=stop_id,
            )
            log(f"[{symbol}] adopted {shares} @ {entry:.2f}; stop @ {stop:.2f} target {target:.2f}")

    # --- main loop ---

    async def _cycle(self) -> None:
        self._reset_day_if_needed()
        if not self._is_rth():
            return
        if self._time_to_flatten():
            await self._flatten_all()
            return

        await self._monitor()

        if not self._entry_window():
            return
        if self.daily_pnl <= DAILY_LOSS_LIMIT:
            return
        held = {s for s, p in (await self._positions()).items() if (p.get("position") or 0) != 0}
        for symbol in SYMBOLS:
            if symbol in self.active or symbol in held or self._in_cooldown(symbol):
                continue
            try:
                await self._try_enter(symbol)
            except Exception as e:
                log(f"[{symbol}] entry check error: {e}")

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | symbols={','.join(SYMBOLS)} "
            f"notional=${TARGET_NOTIONAL:.0f} enter@-{ENTRY_SIGMA}sigma "
            f"target@VWAP-{TARGET_SIGMA_OFFSET}sigma stop@-{STOP_SIGMA}sigma "
            f"time-stop={MAX_HOLD_MINUTES}m"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    algo = VwapReversionAlgo()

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
