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

from utils import (
    BACKEND_URL,
    BackendClient,
    algo_ref,
    close_shifted,
    fills,
    is_rth,
    make_logger,
    now_ny,
    order_work,
    rsi,
    run_algo,
)

# Deep-liquidity index ETFs only: penny-wide books make the reversion edge
# collectable, and diversified underlyings avoid single-name news gaps.
SYMBOLS = [
    s.strip().upper() for s in os.environ.get("VWAP_SYMBOLS", "SPY,QQQ").split(",") if s.strip()
]

# Cadence
CYCLE_SECONDS = 20

# Session windows (US Eastern). Entries skip the trendy first 30 minutes (dips
# there are usually momentum, not stretch) and the drift-prone final hour.
RTH_CLOSE = time(16, 0)
ENTRY_START = time(10, 0)
ENTRY_END = time(15, 0)
FLATTEN_AT = time(15, 55)

# Signal
MIN_BARS = 30  # need a meaningful VWAP/sigma before trading
ENTRY_SIGMA = 2.0  # last close must sit >= 2 sigma below running VWAP
TARGET_SIGMA_OFFSET = 0.25  # take profit at VWAP - 0.25 sigma (don't demand the full touch)
STOP_SIGMA = 2.5  # broker stop 2.5 sigma below entry — past ~-4.5 sigma
# total it's a trend day, not stretch; get out
RSI_PERIOD = 5  # fast RSI over 1-min closes
RSI_OVERSOLD = 25.0  # dip must be washed out, not just drifting
MIN_SIGMA_PCT = 0.0005  # sigma must be >= 0.05% of price or the round-trip
# cost eats the whole reversion

ORDER_REF = algo_ref(
    "vwap_reversion"
)  # BackendClient(owner="vwap_reversion") tags our orders with this

# Sizing / risk
TARGET_NOTIONAL = 1000.0
DAILY_LOSS_LIMIT = -30.0  # halt new entries once realized P&L is below this
COOLDOWN_MINUTES = 20  # per-symbol pause after any exit
MAX_HOLD_MINUTES = 60  # time stop: reversion that hasn't come isn't coming

# Execution
QUOTE_BUFFER_PCT = 0.0005  # cross the touch by 0.05% (books here are penny-wide)
LIMIT_SLIPPAGE_PCT = 0.002  # fallback buffer when no live bid/ask
MAX_SPREAD_PCT = 0.001  # skip entries when spread/mid > 0.1%

ENTRY_SETTLE_SECONDS = 15  # grace before treating a fresh fill as "gone"

log = make_logger("vwap_reversion")


@dataclass
class VwapStats:
    vwap: float  # running VWAP at the last bar
    sigma: float  # stdev of close-vs-running-VWAP deviations
    last: float  # last close
    z: float  # (last - vwap) / sigma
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
    hard_stop_id: int | None = None


class VwapReversionAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="vwap_reversion")
        self.active: dict[str, ActivePosition] = {}
        self.cooldowns: dict[str, datetime] = {}
        self.daily_pnl: float = 0.0
        self._day: date | None = None
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- signal ---

    async def _stats(self, symbol: str) -> VwapStats | None:
        all_bars = await self.backend.history(symbol, "1 min", "1 D", use_rth=True)
        today = now_ny().strftime("%Y%m%d")
        bars = [
            b
            for b in all_bars
            if str(b.get("date", "")).replace("-", "")[:8] == today
            and b.get("close")
            and b.get("volume")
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

    def _entry_window(self) -> bool:
        now = now_ny()
        return ENTRY_START <= now.time() < close_shifted(ENTRY_END, now)

    def _time_to_flatten(self) -> bool:
        # Anchored to today's real close: 12:55 on a 13:00 early-close day.
        now = now_ny()
        return close_shifted(FLATTEN_AT, now) <= now.time() < close_shifted(RTH_CLOSE, now)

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

    @order_work
    async def _try_enter(self, symbol: str) -> None:
        if not await self.backend.market_data_live():
            return  # no new positions on delayed/frozen prices
        stats = await self._stats(symbol)
        if stats is None:
            return
        sigma_pct = stats.sigma / stats.last if stats.last else 0.0
        if sigma_pct < MIN_SIGMA_PCT:
            return  # session too quiet: reversion smaller than the round-trip cost
        if stats.z > -ENTRY_SIGMA or stats.rsi > RSI_OVERSOLD:
            return

        quote = await self.backend.quote(symbol)
        spread = quote.get("spread_pct") if quote else None
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(
                f"[{symbol}] entry skipped: spread {spread * 100:.2f}% > {MAX_SPREAD_PCT * 100:.2f}%"
            )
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
        # Entry with the 2.5σ stop attached (one bracket): protected on fill.
        result = await self.backend.buy_with_stop(symbol, shares, limit_price, stop)
        if result is None:
            return
        filled = result["filled"]
        if filled <= 0:
            log(f"[{symbol}] entry did not fill ({result.get('status')})")
            return

        fill_price = float(result.get("avgFillPrice") or limit_price)
        stop_id = result["stopOrderId"]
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

    @order_work
    async def _release_stop(self, pos: ActivePosition) -> bool:
        """Cancel the protective stop before selling; True once IB confirmed it ended unfilled.

        Not confirmed: it may still be working, so nothing is sold this cycle (a sell beside a
        live stop could sell twice). Filled (all or part) before the cancel landed: the sell
        would be sized for shares the stop already sold and open a short, so nothing is sold.
        What it sold is the stop order's own fill count, not the account's position (on a symbol
        others hold too, that would count their shares as ours): the ledger is capped at what is
        left, the rest is re-protected, and a flat position is booked by _monitor at the stop's
        fills next cycle. The stop's fills unreadable: its id is kept and the next cycle asks again."""
        outcome = await self.backend.cancel_confirmed(pos.hard_stop_id, pos.symbol, pos.shares)
        if outcome == "done":
            pos.hard_stop_id = None
            return True
        if outcome == "unknown":
            log(
                f"[{pos.symbol}] stop {pos.hard_stop_id} cancel not confirmed: exit retried next cycle"
            )
            return False
        stop = await self.backend.order(pos.hard_stop_id)
        if stop is None:
            log(
                f"[{pos.symbol}] stop {pos.hard_stop_id} filled; its fills unreadable: retried next cycle"
            )
            return False
        sold = min(pos.shares, int(float(stop.get("filled") or 0)))
        left = pos.shares - sold
        pos.hard_stop_id = None
        self.backend.cap_owned(pos.symbol, left)
        if left > 0:
            fill_price = float(stop.get("avgFillPrice") or 0.0)
            price = fill_price or pos.stop_price
            realized = (price - pos.entry_price) * sold
            self.daily_pnl += realized
            at = f"@ {price:.2f}" if fill_price else f"~@ {price:.2f} est."
            log(
                f"[{pos.symbol}] stop sold {sold} before its cancel {at} "
                f"realized={realized:+.2f}; {left} left, re-protected"
            )
            pos.shares = left
            pos.hard_stop_id = await self.backend.place_stop(pos.symbol, left, pos.stop_price)
        else:
            log(f"[{pos.symbol}] stop filled before its cancel: exit booked from its fills")
        return False

    @order_work
    async def _sell_position(self, pos: ActivePosition, reason: str) -> bool:
        """Cancel the protective stop (confirmed), then sell at a bid-crossing limit.
        Cancel-then-place — a live SELL stop plus our SELL limit would over-sell."""
        if not await self._release_stop(pos):
            return False

        quote = await self.backend.quote(pos.symbol)
        bid = quote.get("bid") if quote else None
        ref = bid or pos.last_market_price or pos.entry_price
        limit_price = round(ref * (1 - (QUOTE_BUFFER_PCT if bid else LIMIT_SLIPPAGE_PCT)), 2)
        result = await self.backend.fill_limit(pos.symbol, "SELL", pos.shares, limit_price)
        filled = int(result.get("filled") or 0) if result else 0
        if filled < pos.shares:
            # Not flat: re-arm protection and let the next cycle retry the exit.
            log(
                f"[{pos.symbol}] {reason} exit partial/unfilled {filled}/{pos.shares}; re-arming stop"
            )
            if filled > 0:
                pos.shares -= filled
            pos.hard_stop_id = await self.backend.place_stop(pos.symbol, pos.shares, pos.stop_price)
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

    async def _monitor(self, positions: dict[str, dict]) -> None:
        for symbol, pos in list(self.active.items()):
            port = positions.get(symbol)
            if port is None or (port.get("position") or 0) == 0:
                # Broker says flat: the stop (or a manual close) took us out.
                if (now_ny() - pos.entry_time).total_seconds() < ENTRY_SETTLE_SECONDS:
                    continue
                # The stop's fills when they are there; else the last position price seen, which
                # 12-07's three stop fills missed by $0.37-0.52 a share (DIA 506.54 vs 506.91 seen).
                execs = await self.backend.executions()
                filled = fills.exit_fill(
                    execs or [], symbol, ORDER_REF, "SLD", pos.shares, pos.entry_time
                )
                exit_price = filled or pos.last_market_price or pos.entry_price
                realized = (exit_price - pos.entry_price) * pos.shares
                self.daily_pnl += realized
                self.cooldowns[symbol] = now_ny()
                how = f"@ {exit_price:.2f} (fills)" if filled else f"~@ {exit_price:.2f} est."
                log(
                    f"[{symbol}] exited {how} realized={realized:+.2f} (stop) "
                    f"| dailyPnL={self.daily_pnl:+.2f}"
                )
                await self.backend.cancel(pos.hard_stop_id)
                self.active.pop(symbol, None)
                continue

            market_price = float(port.get("marketPrice") or 0.0)
            if market_price > 0:
                pos.last_market_price = market_price

            if await self.backend.stop_failed(symbol, 1, pos.stop_price, market_price):
                await self._sell_position(pos, "stop-failed")
                continue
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
        double-buy; ensure each has exactly one protective stop (the one already
        working is kept: a second beside it could sell twice) and a sane target."""
        positions = await self.backend.owned_positions_answered()
        orders = (await self.backend.open_orders_answered()) if positions else []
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
                if stats
                else round(entry * 1.005, 2)
            )
            stop = round(entry - STOP_SIGMA * stats.sigma, 2) if stats else round(entry * 0.995, 2)
            kept = await self.backend.adopt_exit_order(symbol, orders)
            if kept is not None:
                stop_id, stop = kept.get("orderId"), float(kept.get("auxPrice") or 0.0) or stop
            else:
                stop_id = await self.backend.place_stop(symbol, shares, stop) if stop > 0 else None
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
            log(
                f"[{symbol}] adopted {shares} @ {entry:.2f}; "
                f"{'existing ' if kept else ''}stop @ {stop:.2f} target {target:.2f}"
            )

    # --- main loop ---

    async def _cycle(self) -> None:
        self._reset_day_if_needed()
        if not is_rth(now_ny()):
            return
        if self._time_to_flatten():
            await self._flatten_all()
            return

        # One positions snapshot per cycle, shared by the monitor and the
        # entry gate (it was fetched twice before).
        need_positions = bool(self.active) or self._entry_window()
        positions = await self.backend.positions_or_none() if need_positions else {}
        if positions is None:
            return  # unknown isn't flat: try again next cycle

        await self._monitor(positions)

        if not self._entry_window():
            return
        if self.daily_pnl <= DAILY_LOSS_LIMIT:
            return
        held = {s for s, p in positions.items() if (p.get("position") or 0) != 0}
        for symbol in SYMBOLS:
            if symbol in self.active or symbol in held or self._in_cooldown(symbol):
                continue
            try:
                await self._try_enter(symbol)
            except Exception as e:
                log(f"[{symbol}] entry check error: {e}")

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        await self._flatten_all()

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        """A flatten that couldn't close: each long still held gets its 2.5-sigma stop back, or
        keeps the one still working."""
        out: dict[str, str | None] = {}
        for symbol, shares in held.items():
            pos = self.active.get(symbol)
            if pos is None or shares <= 0:
                out[symbol] = None
                continue
            out[symbol] = await self.backend.protect(symbol, int(shares), pos.stop_price, "SELL")
        return out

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
    run_algo(VwapReversionAlgo(), log)


if __name__ == "__main__":
    main()
