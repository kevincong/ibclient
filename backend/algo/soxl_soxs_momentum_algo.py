"""SOXL / SOXS momentum algo.

Trades the leveraged semiconductor pair as a single regime switch driven by
SOXL momentum (SOXS is its inverse, so one momentum read drives both):

    bullish semis  -> hold SOXL
    bearish semis  -> hold SOXS
    neutral        -> flat

Only one side is held at a time. Works across the regular session, extended
hours, and the overnight session. Outside RTH, IBKR only accepts LIMIT orders
flagged for outside-RTH execution (market orders are rejected), so every order
here is a session-configured marketable limit.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP, so it never
competes with the backend/UI for the market-data session.

Run (backend must be up):
    python backend/algo/soxl_soxs_momentum_algo.py
"""

import asyncio
import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import httpx


BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8000")

LONG_SYMBOL = "SOXL"   # 3x semiconductor bull
SHORT_SYMBOL = "SOXS"  # 3x semiconductor bear (inverse)

# Cadence
CYCLE_SECONDS = 15

# Momentum signal (computed on SOXL). 1-min bars cut indicator lag ~5x vs 5-min.
BAR_SIZE = "1 min"
BAR_DURATION = "1 D"
EMA_FAST = 9              # ~9 min on 1-min bars
EMA_SLOW = 21             # ~21 min on 1-min bars
ROC_LOOKBACK = 6          # bars (~6 min on 1-min bars)
ROC_THRESHOLD = 0.004     # 0.4% directional move required to confirm a regime
SIGNAL_CONFIRM_CYCLES = 1  # 1 = react immediately (no debounce delay)

# Sizing / risk
TARGET_NOTIONAL = 1000.0
LIMIT_SLIPPAGE_PCT = 0.005   # marketable-limit buffer to cross the spread
STOP_LOSS_PCT = 0.03         # software stop (-3%); works in every session
COOLDOWN_MINUTES = 3         # block re-entry after a stop fires

# Sessions (US Eastern)
NY = ZoneInfo("America/New_York")
RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)
EXT_PRE_OPEN = time(4, 0)
EXT_POST_CLOSE = time(20, 0)
OVERNIGHT_VENUE = "OVERNIGHT"  # IBKR overnight session venue (requires permission)


def now_ny() -> datetime:
    return datetime.now(NY)


def log(msg: str) -> None:
    print(f"[{now_ny().strftime('%m-%d %H:%M:%S')}] {msg}", flush=True)


def ema(values: list[float], period: int) -> float:
    k = 2 / (period + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


@dataclass
class Holding:
    symbol: str
    shares: int
    entry_price: float


class SoxlSoxsMomentumAlgo:
    def __init__(self) -> None:
        self.http = httpx.AsyncClient(base_url=BACKEND_URL, timeout=30.0)
        self._pending_target: Optional[str] = None  # "SOXL" | "SOXS" | None
        self._pending_count = 0
        self._cooldown_until: Optional[datetime] = None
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

    async def _post(self, path: str, payload: dict) -> Optional[dict]:
        try:
            r = await self.http.post(path, json=payload)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            log(f"POST {path} failed: {e}")
            return None

    async def _price(self, symbol: str) -> Optional[float]:
        data = await self._get(f"/market/price/{symbol}")
        if not data or not data.get("success"):
            return None
        price = data["data"].get("price")
        return float(price) if price and price > 0 else None

    async def _current_holding(self) -> Optional[Holding]:
        """Source of truth for what we hold: the backend portfolio."""
        data = await self._get("/positions/")
        if not data or not data.get("success"):
            return None
        for item in data.get("data", []):
            sym = item.get("symbol")
            pos = item.get("position") or 0
            if sym in (LONG_SYMBOL, SHORT_SYMBOL) and pos > 0:
                return Holding(
                    symbol=sym,
                    shares=int(pos),
                    entry_price=float(item.get("avgCost") or item.get("marketPrice") or 0.0),
                )
        return None

    # --- sessions ---

    def _session(self) -> str:
        """Return RTH | EXT | OVERNIGHT | CLOSED for the current NY time."""
        now = now_ny()
        wd = now.weekday()  # 0=Mon .. 6=Sun
        t = now.time()

        if wd == 5:  # Saturday
            return "CLOSED"
        if wd == 6:  # Sunday — overnight session reopens ~8pm ET
            return "OVERNIGHT" if t >= EXT_POST_CLOSE else "CLOSED"

        if RTH_OPEN <= t < RTH_CLOSE:
            return "RTH"
        if EXT_PRE_OPEN <= t < RTH_OPEN:
            return "EXT"
        if RTH_CLOSE <= t < EXT_POST_CLOSE:
            return "EXT"
        # 20:00–04:00 overnight; Friday night is closed until Sunday evening
        if t >= EXT_POST_CLOSE:
            return "CLOSED" if wd == 4 else "OVERNIGHT"
        return "OVERNIGHT"  # 00:00–04:00 Tue–Fri

    @staticmethod
    def _order_flags(session: str) -> dict:
        if session == "RTH":
            return {"outside_rth": False, "tif": "DAY", "exchange": "SMART"}
        if session == "EXT":
            return {"outside_rth": True, "tif": "DAY", "exchange": "SMART"}
        # OVERNIGHT routes to IBKR's overnight venue as limit/outsideRth.
        return {"outside_rth": True, "tif": "DAY", "exchange": OVERNIGHT_VENUE}

    # --- momentum signal ---

    async def _signal(self) -> str:
        """Compute regime from SOXL: BULL | BEAR | NEUTRAL."""
        data = await self._get(
            f"/market/history/{LONG_SYMBOL}",
            params={"bar_size": BAR_SIZE, "duration": BAR_DURATION, "use_rth": "false"},
        )
        if not data or not data.get("success"):
            return "NEUTRAL"
        closes = [b["close"] for b in data.get("data", []) if b.get("close")]
        if len(closes) < EMA_SLOW + ROC_LOOKBACK + 1:
            return "NEUTRAL"

        fast = ema(closes, EMA_FAST)
        slow = ema(closes, EMA_SLOW)
        roc = (closes[-1] - closes[-1 - ROC_LOOKBACK]) / closes[-1 - ROC_LOOKBACK]

        if fast > slow and roc > ROC_THRESHOLD:
            return "BULL"
        if fast < slow and roc < -ROC_THRESHOLD:
            return "BEAR"
        return "NEUTRAL"

    @staticmethod
    def _target_for(signal: str) -> Optional[str]:
        return {"BULL": LONG_SYMBOL, "BEAR": SHORT_SYMBOL}.get(signal)

    # --- orders ---

    async def _trade(self, symbol: str, action: str, shares: int, session: str) -> Optional[dict]:
        price = await self._price(symbol)
        if price is None:
            log(f"[{symbol}] no price; skip {action}")
            return None

        slip = LIMIT_SLIPPAGE_PCT if action == "BUY" else -LIMIT_SLIPPAGE_PCT
        limit_price = round(price * (1 + slip), 2)
        payload = {
            "symbol": symbol,
            "action": action,
            "quantity": shares,
            "limit_price": limit_price,
            "wait_fill": True,
            **self._order_flags(session),
        }
        log(f"[{symbol}] {action} {shares} limit @ {limit_price:.2f} ({session})")
        resp = await self._post("/orders/limit", payload)
        return resp.get("data") if resp and resp.get("success") else None

    # --- position transitions ---

    async def _enter(self, symbol: str, session: str) -> None:
        price = await self._price(symbol)
        if price is None:
            return
        shares = int(TARGET_NOTIONAL // price)
        if shares < 1:
            log(f"[{symbol}] notional too small for 1 share @ {price:.2f}")
            return

        result = await self._trade(symbol, "BUY", shares, session)
        filled = int(result.get("filled", 0)) if result else 0
        if filled <= 0:
            log(f"[{symbol}] entry unfilled; no position")
            return
        fill_price = float(result.get("avgFillPrice") or price)
        log(f"[{symbol}] entered {filled} @ {fill_price:.2f}")

    async def _exit(self, holding: Holding, reason: str, session: str) -> None:
        result = await self._trade(holding.symbol, "SELL", holding.shares, session)
        filled = int(result.get("filled", 0)) if result else 0
        if filled < holding.shares:
            log(f"[{holding.symbol}] exit partial/unfilled {filled}/{holding.shares} ({reason})")
            return
        exit_price = float(result.get("avgFillPrice") or holding.entry_price)
        pnl = (exit_price - holding.entry_price) * holding.shares
        log(f"[{holding.symbol}] exited @ {exit_price:.2f} pnl={pnl:+.2f} ({reason})")

    async def _stop_breached(self, holding: Holding) -> bool:
        price = await self._price(holding.symbol)
        if price is None:
            return False
        return price <= holding.entry_price * (1 - STOP_LOSS_PCT)

    # --- cooldown ---

    def _in_cooldown(self) -> bool:
        return self._cooldown_until is not None and now_ny() < self._cooldown_until

    def _start_cooldown(self) -> None:
        self._cooldown_until = now_ny() + timedelta(minutes=COOLDOWN_MINUTES)
        log(f"cooldown until {self._cooldown_until.strftime('%H:%M:%S')} ({COOLDOWN_MINUTES}m)")

    # --- main loop ---

    def _confirm_target(self, target: Optional[str]) -> bool:
        """Debounce regime switches: target must persist SIGNAL_CONFIRM_CYCLES."""
        if target == self._pending_target:
            self._pending_count += 1
        else:
            self._pending_target = target
            self._pending_count = 1
        return self._pending_count >= SIGNAL_CONFIRM_CYCLES

    async def _cycle(self) -> None:
        session = self._session()
        if session == "CLOSED":
            return

        holding = await self._current_holding()

        # Software stop first — protects in every session (no native stops outside RTH).
        if holding and await self._stop_breached(holding):
            await self._exit(holding, "stop", session)
            self._pending_target = None
            self._pending_count = 0
            self._start_cooldown()
            return

        signal = await self._signal()
        target = self._target_for(signal)
        current = holding.symbol if holding else None
        if current == target:
            return
        if not self._confirm_target(target):
            return

        if holding:
            await self._exit(holding, "regime-flip", session)
        # Re-enter only if we're flat and not cooling down after a recent stop.
        if target and not await self._current_holding():
            if self._in_cooldown():
                log(f"[{target}] entry suppressed (cooldown)")
                return
            await self._enter(target, session)

    async def run(self) -> None:
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | pair={LONG_SYMBOL}/{SHORT_SYMBOL} "
            f"notional={TARGET_NOTIONAL} stop={STOP_LOSS_PCT*100:.1f}% cooldown={COOLDOWN_MINUTES}m"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    algo = SoxlSoxsMomentumAlgo()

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
