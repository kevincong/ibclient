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

Risk controls:
  * Orders never rest. Every marketable limit is cancel-replaced — if it doesn't
    fully fill in the wait window the remainder is cancelled immediately, so an
    unfilled order can't fill later as an orphan and accumulate the position.
  * Hard size cap. Entries reconcile the real position first and only top up to
    the target notional, so the book can never drift to 2-3x the intended size.
  * Fail-safe pricing. A snapshot 500/None falls back to the last 1-min bar
    close, then to the last good price, so a price-feed outage neither blinds
    the exit logic nor silently disables the software stop.

Profitability controls (from the 2026-06-26 run review):
  * Limits are priced off the live bid/ask, not a stale "last": buys cross the
    ask, sells cross the bid, with a small buffer. In thin sessions "last" can
    track the wrong side of a wide book, leaving sells resting above the bid
    for many minutes.
  * Spread gate: no NEW entry when the book is wider than MAX_SPREAD_PCT — the
    round-trip cost would dwarf the momentum edge. Exits are never gated.
  * Hysteresis + minimum hold: entering a regime requires a stronger momentum
    reading (ENTER_ROC_THRESHOLD) than staying in it (EXIT_ROC_THRESHOLD), and
    regime-flip exits are deferred for MIN_HOLD_MINUTES. The stop-loss is
    exempt from both. This stops the algo paying the spread to trade noise —
    on 06-26 the one held trade made all the money and every whipsaw lost.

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

import run_logger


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
# Hysteresis: the move needed to ENTER a regime must beat the ~round-trip cost
# (spread + 2x limit buffer), while a held regime persists until momentum
# genuinely reverses past the (narrower) EXIT threshold. One-threshold logic
# flipped BULL->NEUTRAL->BULL on snapshot jitter and churned away the edge.
ENTER_ROC_THRESHOLD = 0.006   # 0.6% directional move to open a regime
EXIT_ROC_THRESHOLD = 0.002    # held regime survives until momentum < 0.2% against it
SIGNAL_CONFIRM_CYCLES = 2     # regime must persist 2 cycles (~30s) before acting
MIN_HOLD_MINUTES = 10         # no regime-flip exit before this age (stop-loss exempt)

# Sizing / risk
TARGET_NOTIONAL = 1000.0
LIMIT_SLIPPAGE_PCT = 0.005   # fallback marketable-limit buffer (no bid/ask available)
QUOTE_BUFFER_PCT = 0.001     # buffer past the touch when pricing off live bid/ask
MAX_SPREAD_PCT = 0.003       # skip NEW entries when spread/mid exceeds this (0.3%)
STOP_LOSS_PCT = 0.03         # software stop (-3%); works in every session
COOLDOWN_MINUTES = 3         # block re-entry after a stop fires
# Orders never rest: an unfilled (or partially filled) limit is cancelled
# immediately so it can't fill later as an orphan and accumulate the position.
WORKING_ORDER_STATES = {"Submitted", "PreSubmitted", "PendingSubmit", "ApiPending"}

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
    line = f"[{now_ny().strftime('%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    run_logger.write_line("soxl_soxs", line)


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
        self._entry_time: Optional[datetime] = None  # for the min-hold gate
        self._running = False
        # Last good price per symbol — fail-safe so a transient price-feed
        # outage neither blinds the exit logic nor disables the software stop.
        self._last_price: dict[str, float] = {}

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

    async def _last_close(self, symbol: str) -> Optional[float]:
        """Most recent 1-min bar close — fallback when the snapshot endpoint fails."""
        data = await self._get(
            f"/market/history/{symbol}",
            params={"bar_size": "1 min", "duration": "1 D", "use_rth": "false"},
        )
        if not data or not data.get("success"):
            return None
        for bar in reversed(data.get("data", [])):
            close = bar.get("close")
            if close and close == close and close > 0:  # skip None/NaN/<=0
                return float(close)
        return None

    async def _quote(self, symbol: str) -> Optional[dict]:
        """Live bid/ask/last from the backend; None when the endpoint fails."""
        data = await self._get(f"/market/quote/{symbol}")
        if data and data.get("success"):
            return data.get("data")
        return None

    async def _price(self, symbol: str) -> Optional[float]:
        """Live snapshot, with fallbacks so a 500/None never blinds the algo.

        Order of preference: live snapshot -> last 1-min bar close -> last good
        price we cached. The cached value keeps the stop and exit logic working
        through a price-feed outage (the 06-26 run held a position naked for
        ~8 min when /market/price returned 500 and this fell through to None).
        """
        data = await self._get(f"/market/price/{symbol}")
        if data and data.get("success"):
            price = data["data"].get("price")
            if price and price > 0:
                self._last_price[symbol] = float(price)
                return float(price)

        bar_close = await self._last_close(symbol)
        if bar_close:
            self._last_price[symbol] = bar_close
            return bar_close

        cached = self._last_price.get(symbol)
        if cached:
            log(f"[{symbol}] price feed unavailable; using last good {cached:.2f}")
        return cached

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

    async def _signal(self, current: Optional[str]) -> str:
        """Compute regime from SOXL: BULL | BEAR | NEUTRAL.

        Hysteresis: opening a regime requires the strong ENTER threshold, but a
        regime we're already holding persists until momentum reverses past the
        narrower EXIT threshold (or the EMA stack flips). This keeps winners
        held through snapshot jitter instead of flipping on every 0.4% wiggle.
        """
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

        if current == LONG_SYMBOL:
            if fast < slow and roc < -ENTER_ROC_THRESHOLD:
                return "BEAR"  # full reversal: flip
            if fast > slow and roc > -EXIT_ROC_THRESHOLD:
                return "BULL"  # trend intact: stay
            return "NEUTRAL"
        if current == SHORT_SYMBOL:
            if fast > slow and roc > ENTER_ROC_THRESHOLD:
                return "BULL"
            if fast < slow and roc < EXIT_ROC_THRESHOLD:
                return "BEAR"
            return "NEUTRAL"

        if fast > slow and roc > ENTER_ROC_THRESHOLD:
            return "BULL"
        if fast < slow and roc < -ENTER_ROC_THRESHOLD:
            return "BEAR"
        return "NEUTRAL"

    @staticmethod
    def _target_for(signal: str) -> Optional[str]:
        return {"BULL": LONG_SYMBOL, "BEAR": SHORT_SYMBOL}.get(signal)

    # --- orders ---

    async def _cancel_order(self, order_id) -> None:
        if order_id is None:
            return
        await self._post(f"/orders/cancel/{order_id}", {})

    async def _cancel_working_orders(self, *symbols: str) -> int:
        """Cancel any still-working orders for the given symbols. Returns count.

        Used to clear orphaned resting limits (the 06-26 run stacked up to 7
        live SELLs / accumulated to 2-3x the intended notional because unfilled
        DAY limits filled later)."""
        data = await self._get("/orders/open")
        if not data or not data.get("success"):
            return 0
        cancelled = 0
        for o in data.get("data", []):
            if o.get("symbol") in symbols and o.get("status") in WORKING_ORDER_STATES:
                await self._cancel_order(o.get("orderId"))
                cancelled += 1
        if cancelled:
            log(f"reconciled {cancelled} stray working order(s) for {','.join(symbols)}")
        return cancelled

    async def _trade(
        self, symbol: str, action: str, shares: int, session: str,
        quote: Optional[dict] = None,
    ) -> Optional[dict]:
        # Price off the live touch when available: buy crosses the ask, sell
        # crosses the bid. Pricing off a stale "last" left sells resting above
        # the bid for ~10 min on 06-26; crossing the touch makes fills
        # deterministic. Fallback: old last-price +/- slippage buffer.
        quote = quote or await self._quote(symbol)
        bid = quote.get("bid") if quote else None
        ask = quote.get("ask") if quote else None
        if action == "BUY" and ask:
            limit_price = round(ask * (1 + QUOTE_BUFFER_PCT), 2)
        elif action == "SELL" and bid:
            limit_price = round(bid * (1 - QUOTE_BUFFER_PCT), 2)
        else:
            price = await self._price(symbol)
            if price is None:
                log(f"[{symbol}] no price (live+fallback); skip {action}")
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
        data = resp.get("data") if resp and resp.get("success") else None
        if data is None:
            return None
        # Cancel-replace: never leave a resting orphan. If the marketable limit
        # didn't fully fill in the wait window, kill the remainder now so it
        # can't fill later and silently accumulate/flip the position.
        filled = int(data.get("filled", 0))
        if filled < shares:
            await self._cancel_order(data.get("orderId"))
        return data

    # --- position transitions ---

    async def _enter(self, symbol: str, session: str) -> None:
        # Spread gate: a wide book means the round-trip cost dwarfs the
        # momentum edge — don't open a NEW position into it. Exits never gate.
        quote = await self._quote(symbol)
        spread = quote.get("spread_pct") if quote else None
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(f"[{symbol}] entry skipped: spread {spread*100:.2f}% > {MAX_SPREAD_PCT*100:.2f}%")
            return

        price = (quote or {}).get("ask") or (quote or {}).get("last") or await self._price(symbol)
        if price is None:
            return
        target_shares = int(TARGET_NOTIONAL // price)
        if target_shares < 1:
            log(f"[{symbol}] notional too small for 1 share @ {price:.2f}")
            return

        # Hard size cap: only ever top up to the target notional. Reconciling the
        # real position before sizing prevents the runaway accumulation seen on
        # 06-26 (held up to 3x the $1k cap after orphan fills compounded).
        holding = await self._current_holding()
        held = holding.shares if (holding and holding.symbol == symbol) else 0
        shares = target_shares - held
        if shares < 1:
            log(f"[{symbol}] already at target size ({held}/{target_shares}); no add")
            return

        result = await self._trade(symbol, "BUY", shares, session, quote=quote)
        filled = int(result.get("filled", 0)) if result else 0
        if filled <= 0:
            log(f"[{symbol}] entry unfilled; no position")
            return
        fill_price = float(result.get("avgFillPrice") or price)
        self._entry_time = now_ny()
        log(f"[{symbol}] entered {filled} @ {fill_price:.2f}")

    async def _exit(self, holding: Holding, reason: str, session: str) -> bool:
        """Sell the full real position. Returns True only when flat."""
        result = await self._trade(holding.symbol, "SELL", holding.shares, session)
        filled = int(result.get("filled", 0)) if result else 0
        if filled < holding.shares:
            log(f"[{holding.symbol}] exit partial/unfilled {filled}/{holding.shares} ({reason})")
            return False
        exit_price = float(result.get("avgFillPrice") or holding.entry_price)
        pnl = (exit_price - holding.entry_price) * holding.shares
        log(f"[{holding.symbol}] exited @ {exit_price:.2f} pnl={pnl:+.2f} ({reason})")
        return True

    async def _stop_breached(self, holding: Holding) -> bool:
        price = await self._price(holding.symbol)
        if price is None:
            # Fail-safe: never silently treat "unknown price" as "stop OK".
            # _price already falls back to last bar / last good price, so this
            # only fires when we have truly never seen a price for the symbol.
            log(f"[{holding.symbol}] WARNING: no price (live+fallback); stop "
                f"UNVERIFIABLE — position currently unprotected")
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
        if holding and self._entry_time is None:
            # Adopted an existing position (e.g. restart): age it from now.
            self._entry_time = now_ny()
        if not holding:
            self._entry_time = None

        # Software stop first — protects in every session (no native stops outside RTH).
        if holding and await self._stop_breached(holding):
            await self._exit(holding, "stop", session)
            self._pending_target = None
            self._pending_count = 0
            self._start_cooldown()
            return

        signal = await self._signal(holding.symbol if holding else None)
        target = self._target_for(signal)
        current = holding.symbol if holding else None
        if current == target:
            return
        if not self._confirm_target(target):
            return

        # Minimum hold: don't churn a fresh position on a regime wobble. The
        # stop-loss above is exempt — this only defers regime-flip exits.
        if holding and self._entry_time is not None:
            age_min = (now_ny() - self._entry_time).total_seconds() / 60.0
            if age_min < MIN_HOLD_MINUTES:
                log(
                    f"[{holding.symbol}] regime->{'flat' if target is None else target} "
                    f"deferred: held {age_min:.1f}m < min {MIN_HOLD_MINUTES}m"
                )
                return

        if holding and not await self._exit(holding, "regime-flip", session):
            # Exit didn't fully fill; stay put rather than flip while still
            # holding. The unfilled remainder was already cancelled in _trade.
            return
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
        # Start clean: clear any leftover resting orders from a prior run.
        await self._cancel_working_orders(LONG_SYMBOL, SHORT_SYMBOL)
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
