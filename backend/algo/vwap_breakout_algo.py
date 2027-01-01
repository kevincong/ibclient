"""VWAP breakout algo: with the move once an index ETF has left its usual range for the time of day.

Until 2026-12-25 this file bought dips below the session VWAP (hence its name, which stays: ledger,
logs and history hang on it). That earned nothing before costs in any test. A research team then
looked for something better around the same VWAP; this rule beat it on 2022-2024, days nobody had
looked at (SPY / QQQ, 712 days: +7.5 bp a trade before costs against -0.6).

The rule, for each symbol, on its own 1-minute RTH bars, looked at every 30 minutes from 10:00:
  * usual range: the mean move from the open at this time of day over the last 14 sessions, added
    above the higher and below the lower of today's open and yesterday's close
  * ENTER in the direction of the move when the last close is outside that range and on the same
    side of the session VWAP (long above both, short below both); the last entry look is 15:00
  * STOP at the VWAP, resting at the broker from the first fill, moved at each later look, only
    ever closer; a close beyond it at a look is sold at once
  * out 5 minutes before the close

Why it could pay: a day that has left its usual range carries traders who must go the same way
before the close (hedgers, leveraged funds, stopped-out faders). Two thirds of the trades end at
the stop; a few long days pay for them.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP, so it never
competes with the backend/UI for the market-data session.

Run (backend must be up):
    python backend/algo/vwap_breakout_algo.py
"""

import asyncio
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
    run_algo,
)

# Deep-liquidity index ETFs only: the edge is a few basis points, which a wide book would eat.
SYMBOLS = [
    s.strip().upper() for s in os.environ.get("VWAP_SYMBOLS", "SPY,QQQ").split(",") if s.strip()
]

# Cadence
CYCLE_SECONDS = 10

# Session windows (US Eastern); moved with an early close
RTH_CLOSE = time(16, 0)
FIRST_LOOK = time(10, 0)
ENTRY_END = time(15, 0)  # the last look that may enter
FLATTEN_AT = time(15, 55)
LOOK_MINUTES = 30
LOOK_DELAY_SECONDS = 3  # the minute that has just ended is final by then
LOOK_WINDOW_SECONDS = 180  # a look that can't be read by then is skipped

# Signal
NOISE_DAYS = 14  # sessions behind the usual range; no trade at a time of day with fewer
HISTORY = "2 M"  # of 30-minute bars: enough for NOISE_DAYS with half days in between

ORDER_REF = algo_ref(
    "vwap_reversion"
)  # BackendClient(owner="vwap_reversion") tags our orders with this

# Sizing / risk
# $5,000, not $1,000: the least commission of an order makes a $1,000 round trip cost ~8 bp at
# Tiered, more than the rule earns; at $5,000 it is ~2.6 bp (owner's decision, 2026-12-25).
TARGET_NOTIONAL = 5000.0
DAILY_LOSS_LIMIT = -200.0  # no new entries once realized P&L is below this

# Execution
QUOTE_BUFFER_PCT = 0.0005  # cross the touch by 0.05% (books here are penny-wide)
LIMIT_SLIPPAGE_PCT = 0.002  # fallback buffer when no live bid/ask
MAX_SPREAD_PCT = 0.001  # skip entries when spread/mid > 0.1%

ENTRY_SETTLE_SECONDS = 15  # grace before treating a fresh fill as "gone"

log = make_logger("vwap_reversion")


@dataclass
class Look:
    """What one look at a symbol sees."""

    close: float  # of the minute that has just ended
    vwap: float
    up: float  # the usual range for this time of day
    down: float

    @property
    def side(self) -> int:
        """+1 above the range and VWAP, -1 below both, else 0."""
        if self.close > max(self.up, self.vwap):
            return 1
        return -1 if self.close < min(self.down, self.vwap) else 0


@dataclass
class ActivePosition:
    symbol: str
    side: int  # +1 long, -1 short
    shares: int
    entry_price: float
    stop_price: float
    entry_time: datetime
    last_market_price: float = 0.0
    hard_stop_id: int | None = None
    closing: str = ""  # why it is being closed, until it is flat
    stopped: bool = False  # its stop filled completely: nothing left to close or protect


def _when(bar: dict) -> datetime:
    return datetime.fromisoformat(str(bar["date"]))


def usual_moves(rows: list[dict], today: date) -> tuple[dict[time, float], float | None]:
    """From 30-minute RTH bars: {time of day: mean |close / that session's open - 1|} over the last
    NOISE_DAYS sessions before ``today`` that have the bar ending then, and yesterday's close."""
    opens: dict[date, float] = {}
    moves: dict[time, list[float]] = {}
    last = None
    for bar in rows:
        start = _when(bar)
        if start.date() >= today or not bar.get("open") or not bar.get("close"):
            continue
        first = opens.setdefault(start.date(), bar["open"])
        ends = (start + timedelta(minutes=LOOK_MINUTES)).time()
        moves.setdefault(ends, []).append(abs(bar["close"] / first - 1))
        last = bar["close"]
    usual = {
        at: sum(seen[-NOISE_DAYS:]) / NOISE_DAYS
        for at, seen in moves.items()
        if len(seen) >= NOISE_DAYS
    }
    return usual, last


def look_at(rows: list[dict], at: datetime, usual: float, prev_close: float) -> Look | None:
    """The look at ``at`` from today's 1-minute bars; None unless the minute before it is there."""
    bars = [
        b
        for b in rows
        if (start := _when(b)).date() == at.date()
        and start.time() < at.time()
        and b.get("close")
        and b.get("volume")
    ]
    if not bars or _when(bars[-1]).time() != (at - timedelta(minutes=1)).time():
        return None
    volume = sum(b["volume"] for b in bars)
    vwap = sum((b["high"] + b["low"] + b["close"]) / 3 * b["volume"] for b in bars) / volume
    first = bars[0]["open"]
    return Look(
        close=bars[-1]["close"],
        vwap=vwap,
        up=max(first, prev_close) * (1 + usual),
        down=min(first, prev_close) * (1 - usual),
    )


class VwapReversionAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="vwap_reversion")
        self.active: dict[str, ActivePosition] = {}
        self.looked: dict[str, datetime] = {}  # the last look done, by symbol
        self.usual: dict[str, tuple[date, dict[time, float], float]] = {}
        self.daily_pnl: float = 0.0
        self._day: date | None = None
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- signal ---

    async def _usual(self, symbol: str) -> tuple[dict[time, float], float] | None:
        """The symbol's usual moves by time of day and yesterday's close, read once a day."""
        today = now_ny().date()
        known = self.usual.get(symbol)
        if known is None or known[0] != today:
            rows = await self.backend.history(symbol, "30 mins", HISTORY, use_rth=True)
            usual, prev_close = usual_moves(rows, today)
            if not usual or not prev_close:
                return None
            known = self.usual[symbol] = (today, usual, prev_close)
        return known[1], known[2]

    async def _look(self, symbol: str, at: datetime) -> Look | None:
        usual = await self._usual(symbol)
        if usual is None or at.time() not in usual[0]:
            return None
        rows = await self.backend.history(symbol, "1 min", "1 D", use_rth=True)
        return look_at(rows, at, usual[0][at.time()], usual[1])

    # --- gating ---

    def _due_look(self) -> datetime | None:
        """The look the clock is at, for LOOK_WINDOW_SECONDS after it."""
        now = now_ny()
        at = now.replace(minute=now.minute // LOOK_MINUTES * LOOK_MINUTES, second=0, microsecond=0)
        since = (now - at).total_seconds()
        if not LOOK_DELAY_SECONDS <= since <= LOOK_WINDOW_SECONDS:
            return None
        return at if FIRST_LOOK <= at.time() < close_shifted(FLATTEN_AT, now) else None

    def _may_enter(self, at: datetime) -> bool:
        return at.time() <= close_shifted(ENTRY_END, at) and self.daily_pnl > DAILY_LOSS_LIMIT

    def _time_to_flatten(self) -> bool:
        # Anchored to today's real close: 12:55 on a 13:00 early-close day.
        now = now_ny()
        return close_shifted(FLATTEN_AT, now) <= now.time() < close_shifted(RTH_CLOSE, now)

    def _reset_day_if_needed(self) -> None:
        today = now_ny().date()
        if self._day != today:
            self._day = today
            self.daily_pnl = 0.0
            log("new session: daily P&L reset")

    # --- entries ---

    @order_work
    async def _try_enter(self, symbol: str, look: Look) -> None:
        side = look.side
        if not side:  # said, so that a quiet look can be told from none
            log(
                f"[{symbol}] entry skipped: {look.close:.2f} is not past its usual range "
                f"{look.down:.2f}..{look.up:.2f} and VWAP {look.vwap:.2f}"
            )
            return
        if not await self.backend.market_data_live():
            log(f"[{symbol}] entry skipped: market data not live")
            return
        quote = await self.backend.quote(symbol) or {}
        bid, ask, spread = quote.get("bid"), quote.get("ask"), quote.get("spread_pct")
        if not bid or not ask:
            log(f"[{symbol}] entry skipped: no live bid/ask")
            return
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(
                f"[{symbol}] entry skipped: spread {spread * 100:.2f}% > {MAX_SPREAD_PCT * 100:.2f}%"
            )
            return
        stop = round(look.vwap, 2)
        if side * ((bid if side > 0 else ask) - stop) <= 0:
            log(f"[{symbol}] entry skipped: already back at VWAP {stop:.2f}")
            return
        limit_price = round((ask if side > 0 else bid) * (1 + side * QUOTE_BUFFER_PCT), 2)
        shares = int(TARGET_NOTIONAL * await self.backend.size_today() // limit_price)
        if shares < 1:
            return

        action = "BUY" if side > 0 else "SELL"
        log(
            f"[{symbol}] {look.close:.2f} is {'above' if side > 0 else 'below'} its usual range "
            f"{look.down:.2f}..{look.up:.2f}: {action} {shares} @ {limit_price:.2f} stop {stop:.2f}"
        )
        # One bracket: the stop is live at the broker the instant the entry fills.
        result = await self.backend.enter_with_stop(symbol, action, shares, limit_price, stop)
        if result is None:
            return
        filled = result["filled"]
        if filled <= 0:
            log(f"[{symbol}] entry did not fill ({result.get('status')})")
            return

        fill_price = float(result.get("avgFillPrice") or limit_price)
        log(f"[{symbol}] filled {filled} @ {fill_price:.2f} | stop @ {stop:.2f}")
        self.active[symbol] = ActivePosition(
            symbol=symbol,
            side=side,
            shares=filled,
            entry_price=fill_price,
            stop_price=stop,
            entry_time=now_ny(),
            last_market_price=fill_price,
            hard_stop_id=result["stopOrderId"],
        )

    # --- exits / management ---

    async def _place_stop(self, pos: ActivePosition, level: float) -> int | None:
        action = "SELL" if pos.side > 0 else "BUY"
        return await self.backend.place_stop(pos.symbol, pos.shares, level, action)

    @order_work
    async def _release_stop(self, pos: ActivePosition) -> bool:
        """Cancel the protective stop before replacing it or closing; True once IB confirmed it
        ended unfilled.

        Not confirmed: it may still be working, so nothing is sent this cycle (an order beside a
        live stop could close twice). Filled (all or part) before the cancel landed: an order for
        the old size would open the reverse position. What it closed is the stop order's own fill
        count, not the account's position (on a symbol others hold too, that would count their
        shares as ours): the ledger is capped at what is left, the rest is re-protected, and a flat
        position is booked by _monitor at the stop's fills next cycle. The stop's fills unreadable:
        its id is kept and the next cycle asks again."""
        outcome = await self.backend.cancel_confirmed(
            pos.hard_stop_id, pos.symbol, pos.side * pos.shares
        )
        if outcome == "done":
            pos.hard_stop_id = None
            return True
        if outcome == "unknown":
            log(f"[{pos.symbol}] stop {pos.hard_stop_id} cancel not confirmed: retried next cycle")
            return False
        stop = await self.backend.order(pos.hard_stop_id)
        if stop is None:
            log(
                f"[{pos.symbol}] stop {pos.hard_stop_id} filled; its fills unreadable: retried next cycle"
            )
            return False
        closed = min(pos.shares, int(float(stop.get("filled") or 0)))
        left = pos.shares - closed
        pos.hard_stop_id = None
        self.backend.cap_owned(pos.symbol, left)
        if left > 0:
            fill_price = float(stop.get("avgFillPrice") or 0.0)
            price = fill_price or pos.stop_price
            realized = pos.side * (price - pos.entry_price) * closed
            self.daily_pnl += realized
            at = f"@ {price:.2f}" if fill_price else f"~@ {price:.2f} est."
            log(
                f"[{pos.symbol}] stop closed {closed} before its cancel {at} "
                f"realized={realized:+.2f}; {left} left, re-protected"
            )
            pos.shares = left
            pos.hard_stop_id = await self._place_stop(pos, pos.stop_price)
        else:
            pos.stopped = True
            log(f"[{pos.symbol}] stop filled before its cancel: exit booked from its fills")
        return False

    @order_work
    async def _move_stop(self, pos: ActivePosition, level: float) -> None:
        """Cancel-then-place (a moment without a stop): two live stops would close twice."""
        if not await self._release_stop(pos):
            return
        pos.hard_stop_id = await self._place_stop(pos, level)
        if pos.hard_stop_id is not None:
            log(f"[{pos.symbol}] stop {pos.stop_price:.2f} -> {level:.2f} (VWAP)")
            pos.stop_price = level
            return
        pos.hard_stop_id = await self._place_stop(pos, pos.stop_price)
        log(f"[{pos.symbol}] stop error: not moved to {level:.2f}; old one put back")

    async def _follow(self, pos: ActivePosition, look: Look) -> None:
        """A look at a position: its stop goes to VWAP if that is closer; past it, out."""
        level = round(look.vwap, 2)
        if pos.side * (level - pos.stop_price) < 0:
            level = pos.stop_price
        if pos.side * (look.close - level) <= 0:
            await self._close_position(pos, "vwap")
        elif level != pos.stop_price:
            await self._move_stop(pos, level)

    @order_work
    async def _close_position(self, pos: ActivePosition, reason: str) -> bool:
        """Cancel the protective stop (confirmed), then close at a limit across the touch.
        Not flat after it: the stop goes back and the next cycle tries again."""
        if pos.stopped:
            return False
        pos.closing = reason
        if not await self._release_stop(pos):
            return False

        quote = await self.backend.quote(pos.symbol) or {}
        touch = quote.get("bid" if pos.side > 0 else "ask")
        ref = touch or pos.last_market_price or pos.entry_price
        buffer = QUOTE_BUFFER_PCT if touch else LIMIT_SLIPPAGE_PCT
        limit_price = round(ref * (1 - pos.side * buffer), 2)
        action = "SELL" if pos.side > 0 else "BUY"
        result = await self.backend.fill_limit(pos.symbol, action, pos.shares, limit_price)
        filled = int(result.get("filled") or 0) if result else 0
        if filled < pos.shares:
            log(
                f"[{pos.symbol}] {reason} exit partial/unfilled {filled}/{pos.shares}; re-arming stop"
            )
            pos.shares -= filled
            pos.hard_stop_id = await self._place_stop(pos, pos.stop_price)
            return False

        exit_price = float(result.get("avgFillPrice") or limit_price)
        self._book(pos, exit_price, f"@ {exit_price:.2f}", reason)
        return True

    def _book(self, pos: ActivePosition, price: float, how: str, reason: str) -> None:
        realized = pos.side * (price - pos.entry_price) * pos.shares
        self.daily_pnl += realized
        log(
            f"[{pos.symbol}] exited {how} realized={realized:+.2f} "
            f"({reason}) | dailyPnL={self.daily_pnl:+.2f}"
        )
        self.active.pop(pos.symbol, None)

    async def _monitor(self, positions: dict[str, dict]) -> None:
        for symbol, pos in list(self.active.items()):
            port = positions.get(symbol)
            if pos.stopped or port is None or (port.get("position") or 0) == 0:
                # Broker says flat: the stop (or a manual close) took us out.
                settling = (now_ny() - pos.entry_time).total_seconds() < ENTRY_SETTLE_SECONDS
                if settling and not pos.stopped:
                    continue
                # The stop's fills when they are there; else the last position price seen, which
                # 12-07's three stop fills missed by $0.37-0.52 a share (DIA 506.54 vs 506.91 seen).
                filled = fills.exit_fill(
                    await self.backend.executions() or [],
                    symbol,
                    ORDER_REF,
                    "SLD" if pos.side > 0 else "BOT",
                    pos.shares,
                    pos.entry_time,
                )
                price = filled or pos.last_market_price or pos.entry_price
                how = f"@ {price:.2f} (fills)" if filled else f"~@ {price:.2f} est."
                self._book(pos, price, how, "stop")
                await self.backend.cancel(pos.hard_stop_id)
                continue

            market_price = float(port.get("marketPrice") or 0.0)
            if market_price > 0:
                pos.last_market_price = market_price
            if pos.closing:
                await self._close_position(pos, pos.closing)
            elif await self.backend.stop_failed(symbol, pos.side, pos.stop_price, market_price):
                await self._close_position(pos, "stop-failed")
            elif pos.hard_stop_id is None:  # it couldn't be placed: never left without one
                pos.hard_stop_id = await self._place_stop(pos, pos.stop_price)

    async def _flatten_all(self) -> None:
        for pos in list(self.active.values()):
            await self._close_position(pos, "eod-flatten")

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt the algo's own positions so a restart doesn't enter twice; ensure each has exactly
        one protective stop (the one already working is kept: a second beside it could close
        twice). Without one: at today's VWAP, or 0.5% from the price if VWAP is on its wrong side
        or unknown (the next look then decides)."""
        positions = await self.backend.owned_positions_answered()
        orders = (await self.backend.open_orders_answered()) if positions else []
        for symbol, item in positions.items():
            held = int(item.get("position") or 0)
            entry = float(item.get("avgCost") or item.get("marketPrice") or 0.0)
            if symbol not in SYMBOLS or not held or entry <= 0:
                continue
            side = 1 if held > 0 else -1
            price = float(item.get("marketPrice") or entry)
            pos = ActivePosition(
                symbol=symbol,
                side=side,
                shares=abs(held),
                entry_price=entry,
                stop_price=round(price * (1 - side * 0.005), 2),
                entry_time=now_ny(),
                last_market_price=price,
            )
            kept = await self.backend.adopt_exit_order(
                symbol, orders, "SELL" if side > 0 else "BUY"
            )
            if kept is not None:
                pos.hard_stop_id = kept.get("orderId")
                pos.stop_price = float(kept.get("auxPrice") or 0.0) or pos.stop_price
            else:
                vwap = await self._vwap_now(symbol)
                if vwap and side * (price - vwap) > 0:
                    pos.stop_price = round(vwap, 2)
                pos.hard_stop_id = await self._place_stop(pos, pos.stop_price)
            self.active[symbol] = pos
            log(
                f"[{symbol}] adopted {held} @ {entry:.2f}; "
                f"{'existing ' if kept else ''}stop @ {pos.stop_price:.2f}"
            )

    async def _vwap_now(self, symbol: str) -> float | None:
        rows = await self.backend.history(symbol, "1 min", "1 D", use_rth=True)
        today = [b for b in rows if _when(b).date() == now_ny().date() and b.get("volume")]
        volume = sum(b["volume"] for b in today)
        value = sum((b["high"] + b["low"] + b["close"]) / 3 * b["volume"] for b in today)
        return value / volume if volume else None

    # --- main loop ---

    async def _cycle(self) -> None:
        self._reset_day_if_needed()
        if not is_rth(now_ny()):
            return
        if self._time_to_flatten():
            await self._flatten_all()
            return

        at = self._due_look()
        due = [s for s in SYMBOLS if at is not None and self.looked.get(s) != at]
        positions = await self.backend.positions_or_none() if self.active or due else {}
        if positions is None:
            return  # unknown isn't flat: try again next cycle

        await self._monitor(positions)
        for symbol in due:
            try:
                await self._do_look(symbol, at, positions)
            except Exception as e:
                log(f"[{symbol}] look error: {e}")

    async def _do_look(self, symbol: str, at: datetime, positions: dict[str, dict]) -> None:
        pos = self.active.get(symbol)
        if pos is None and not self._may_enter(at):
            return
        look = await self._look(symbol, at)
        if look is None:
            return  # not readable yet: asked again until the window ends
        self.looked[symbol] = at
        if pos is not None:
            if not pos.closing:
                await self._follow(pos, look)
        elif not (positions.get(symbol) or {}).get("position"):  # never beside somebody's shares
            await self._try_enter(symbol, look)

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        await self._flatten_all()

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        """A flatten that couldn't close: each position still held gets its stop back, or keeps
        the one still working."""
        out: dict[str, str | None] = {}
        for symbol, shares in held.items():
            pos = self.active.get(symbol)
            if pos is None or not shares:
                out[symbol] = None
                continue
            action = "SELL" if pos.side > 0 else "BUY"
            out[symbol] = await self.backend.protect(
                symbol, int(abs(shares)), pos.stop_price, action
            )
        return out

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | symbols={','.join(SYMBOLS)} "
            f"notional=${TARGET_NOTIONAL:.0f} looks every {LOOK_MINUTES}m from {FIRST_LOOK:%H:%M}, "
            f"usual range over {NOISE_DAYS} sessions, stop at VWAP"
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
