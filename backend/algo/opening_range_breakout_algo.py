"""Opening Range Breakout (ORB) algo.

Classic intraday momentum strategy on a fixed list of liquid, high-beta
symbols: build each symbol's 9:30–9:45 opening range, then buy the first
volume-confirmed breakout above the range high. Risk is defined by the range
itself — the initial stop sits at the range midpoint, so position size is
derived from a fixed dollar risk per trade rather than a fixed notional.

Management mirrors the top-trade-rate algo's asymmetric ladder:
    +1R  -> hard stop ratchets to break-even after all costs (worst case a scratch)
    +2R  -> graduate to a trailing stop sized off the range (let it run)

Edges that make ORB pay are concentrated early — entries are only taken until
late morning, and everything is flattened before the close. One attempt per
symbol per day: a failed breakout is done, not re-tried into chop. The day's
attempts are saved in ``logs/orb.day.json`` (``utils.day_state``), so a restart
keeps them; without that file, today's ORB buys in the fills stand in.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP, so it never
competes with the backend/UI for the market-data session.

Universe from a scanner (off by default): with ``ORB_UNIVERSE_SCAN`` set to
an IB scan code (e.g. ``SCAN_stVolumeVsAvg5min_DESC``, market-wide stocks in
play by 5-minute volume against their own average), the day's symbols are
the scan's top ``UNIVERSE_TOP`` at ``UNIVERSE_AT`` (09:46: the Scan
Recorder's 09:45 snapshot, so a backtest on the recordings sees the same
list), filtered like the recorder (price > $5, average volume > 1M, market
cap > $1B, common stock). Zarattini/Barbon/Aziz (2024) find opening-range
breakouts pay on high-relative-volume names, not on a fixed list. Nothing is
entered until that day's list is known; a failed scan is retried every cycle
until the entry cutoff.

Run (backend must be up):
    python backend/algo/opening_range_breakout_algo.py
"""

import asyncio
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time

from utils import (
    BACKEND_URL,
    BackendClient,
    algo_ref,
    breakeven_stop,
    close_shifted,
    fills,
    half_spread,
    is_rth,
    make_logger,
    now_ny,
    order_work,
    run_algo,
)
from utils.day_state import DayState

# Liquid, high-beta names where the opening range is well-defined and the
# spread is a rounding error relative to the range.
SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get("ORB_SYMBOLS", "TSLA,NVDA,AMD,META,QQQ,SPY").split(",")
    if s.strip()
]

# Universe from an IB scan instead of SYMBOLS ("" = the fixed list). The
# filters match backtest.scans.JOBS (the Scan Recorder), so the live scan and
# the recorded one a backtest replays ask IB the same question.
UNIVERSE_SCAN = os.environ.get("ORB_UNIVERSE_SCAN", "").strip()
UNIVERSE_TOP = int(os.environ.get("ORB_UNIVERSE_TOP", "20"))
UNIVERSE_AT = time(9, 46)
UNIVERSE_PARAMS = {
    "price_above": "5",
    "avg_volume_above": "1000000",
    "market_cap_above_m": "1000",
    "filter": "stkTypes=inc:CORP",
}

# Cadence
CYCLE_SECONDS = 10
BREAKOUT_CHECK_DURATION = "1800 S"  # bars fetched per breakout check once the
# range is built (only the last bar is used)

# Opening range definition (regular session, US Eastern)
RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)
OR_END = time(9, 45)  # 15-minute opening range
OR_MIN_BARS = 12  # require most of the window's 1-min bars
ENTRY_CUTOFF = time(11, 30)  # ORB edge decays after late morning
FLATTEN_AT = time(15, 55)  # liquidate everything before the close

# Breakout confirmation
BREAKOUT_BUFFER_PCT = 0.0005  # close must clear the range high by 0.05%
VOLUME_MULT = 1.2  # breakout bar volume vs average OR bar volume
MIN_OR_RANGE_PCT = 0.0015  # <0.15% range: stop too tight, noise stops it out
MAX_OR_RANGE_PCT = 0.03  # >3% range: news candle, risk undefined

# Sizing / risk — size from dollar risk, not notional: shares = RISK / (entry-stop)
RISK_PER_TRADE = 15.0  # $ lost if the initial stop is hit
MAX_NOTIONAL = 1500.0  # hard cap regardless of how tight the stop is
MAX_CONCURRENT = 3
DAILY_LOSS_LIMIT = -40.0  # halt new entries once realized P&L is below this
ORDER_REF = algo_ref("orb")  # BackendClient(owner="orb") tags our orders with this

# Execution
QUOTE_BUFFER_PCT = 0.001  # cross the touch by 0.1% (marketable limit)
LIMIT_SLIPPAGE_PCT = 0.003  # fallback buffer when no live bid/ask
MAX_SPREAD_PCT = 0.002  # skip entries when spread/mid > 0.2%

# Management ladder (multiples of R = entry - initial stop)
BREAKEVEN_AT_R = 1.0  # ratchet stop to entry at +1R
TRAIL_AT_R = 2.0  # graduate to a trailing stop at +2R
TRAIL_MIN_PCT = 0.5  # trailing width clamp (percent of price)
TRAIL_MAX_PCT = 2.0

ENTRY_SETTLE_SECONDS = 15  # grace before treating a fresh fill as "gone"

log = make_logger("orb")


@dataclass
class OpeningRange:
    high: float
    low: float
    avg_volume: float

    @property
    def mid(self) -> float:
        return (self.high + self.low) / 2.0


@dataclass
class ActivePosition:
    symbol: str
    shares: int
    entry_price: float
    stop_price: float  # initial stop (range mid)
    entry_time: datetime
    last_market_price: float = 0.0
    hard_stop_id: int | None = None
    trailing_id: int | None = None
    trailing_placed: bool = False
    breakeven_moved: bool = False
    breakeven_price: float = 0.0  # break-even after all costs, once ratcheted

    @property
    def r_per_share(self) -> float:
        return max(self.entry_price - self.stop_price, 0.01)


class OpeningRangeBreakoutAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="orb")
        self.ranges: dict[str, OpeningRange] = {}
        self.active: dict[str, ActivePosition] = {}
        self.traded_today: set[str] = set()  # the day's one-shots, saved in day_state
        self.day_state = DayState("orb")
        self.universe: list[str] = [] if UNIVERSE_SCAN else list(SYMBOLS)
        self.daily_pnl: float = 0.0  # what the loss limit reads
        self._estimated_pnl: float = 0.0  # this run's own sum of exit estimates
        self._pnl_stale = True  # re-read daily_pnl from today's fills
        self._day: date | None = None
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- backend HTTP ---

    async def _today_bars(self, symbol: str, duration: str = "1 D") -> list[dict]:
        bars = await self.backend.history(symbol, "1 min", duration, use_rth=True)
        today = now_ny().strftime("%Y%m%d")
        return [b for b in bars if str(b.get("date", "")).replace("-", "")[:8] == today]

    # --- session gating ---

    def _entry_window(self) -> bool:
        t = now_ny().time()
        return OR_END <= t < ENTRY_CUTOFF

    def _time_to_flatten(self) -> bool:
        # Anchored to today's real close: 12:55 on a 13:00 early-close day.
        now = now_ny()
        return close_shifted(FLATTEN_AT, now) <= now.time() < close_shifted(RTH_CLOSE, now)

    def _reset_day_if_needed(self) -> None:
        today = now_ny().date()
        if self._day != today:
            self._day = today
            self.ranges.clear()
            saved = self.day_state.load(today).get("traded")
            self.traded_today = {str(s) for s in saved} if isinstance(saved, list) else set()
            if UNIVERSE_SCAN:
                self.universe = []
            self.daily_pnl = self._estimated_pnl = 0.0
            self._pnl_stale = True
            log("new session: ranges/one-shots/daily P&L reset")
            if self.traded_today:
                log(f"today's attempts so far (saved): {','.join(sorted(self.traded_today))}")

    def _burn(self, symbol: str) -> None:
        """Use up ``symbol``'s one attempt today, saved so a restart doesn't give it another."""
        self.traded_today.add(symbol)
        if self._day is not None and not self.day_state.save(
            self._day, traded=sorted(self.traded_today)
        ):
            log(f"[{symbol}] could not save today's attempts to {self.day_state.path}")

    async def _load_universe(self) -> bool:
        """Today's symbols from ``UNIVERSE_SCAN`` (once, from ``UNIVERSE_AT``)."""
        if self.universe:
            return True
        if not UNIVERSE_SCAN or now_ny().time() < UNIVERSE_AT:
            return False
        params = {**UNIVERSE_PARAMS, "limit": UNIVERSE_TOP}
        data = await self.backend.get(f"/watchlist/scan/{UNIVERSE_SCAN}", params=params)
        symbols = ((data or {}).get("data") or {}).get("symbols") or []
        if not symbols:
            return False  # failed or empty: ask again next cycle
        self.universe = [s.upper() for s in symbols[:UNIVERSE_TOP]]
        log(f"universe from {UNIVERSE_SCAN}: {','.join(self.universe)}")
        return True

    # --- opening range ---

    async def _build_range(self, symbol: str) -> OpeningRange | None:
        """Compute the 9:30–9:45 range from today's 1-min bars (once per day)."""
        bars = await self._today_bars(symbol)
        or_bars = []
        for b in bars:
            # Bar dates arrive as e.g. "2026-07-02 09:31:00-04:00" or
            # "20260702 09:31:00"; grab the first HH:MM:SS in the string.
            m = re.search(r"(\d{2}):(\d{2}):\d{2}", str(b.get("date", "")))
            if not m:
                continue
            hhmm = time(int(m.group(1)), int(m.group(2)))
            if RTH_OPEN <= hhmm < OR_END:
                or_bars.append(b)
        if len(or_bars) < OR_MIN_BARS:
            return None
        highs = [b["high"] for b in or_bars if b.get("high")]
        lows = [b["low"] for b in or_bars if b.get("low")]
        vols = [b["volume"] for b in or_bars if b.get("volume")]
        if not highs or not lows or not vols:
            return None
        rng = OpeningRange(high=max(highs), low=min(lows), avg_volume=sum(vols) / len(vols))
        range_pct = (rng.high - rng.low) / rng.low if rng.low else 0.0
        log(
            f"[{symbol}] OR {rng.low:.2f}-{rng.high:.2f} "
            f"({range_pct * 100:.2f}%) avg_vol={rng.avg_volume:.0f}"
        )
        if not (MIN_OR_RANGE_PCT <= range_pct <= MAX_OR_RANGE_PCT):
            log(f"[{symbol}] range outside tradable band; no trade today")
            self._burn(symbol)  # the range won't change
        return rng

    # --- entries ---

    async def _check_breakout(self, symbol: str) -> None:
        if not await self.backend.market_data_live():
            return  # no new positions on delayed/frozen prices
        rng = self.ranges.get(symbol)
        if rng is None:
            rng = await self._build_range(symbol)
            if rng is None:
                return
            self.ranges[symbol] = rng
        if symbol in self.traded_today:
            return

        # Only the latest bar matters once the range exists; a short request
        # is far cheaper than re-fetching the whole session every cycle.
        bars = await self._today_bars(symbol, duration=BREAKOUT_CHECK_DURATION)
        if not bars:
            return
        last = bars[-1]
        close = last.get("close") or 0.0
        volume = last.get("volume") or 0.0
        trigger = rng.high * (1 + BREAKOUT_BUFFER_PCT)
        if close <= trigger:
            return
        if volume < VOLUME_MULT * rng.avg_volume:
            log(
                f"[{symbol}] breakout {close:.2f} > {trigger:.2f} but volume "
                f"{volume:.0f} < {VOLUME_MULT}x OR avg {rng.avg_volume:.0f}; waiting"
            )
            return

        await self._open_position(symbol, rng, close)

    @order_work
    async def _open_position(self, symbol: str, rng: OpeningRange, ref_price: float) -> None:
        quote = await self.backend.quote(symbol)
        spread = quote.get("spread_pct") if quote else None
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(
                f"[{symbol}] entry skipped: spread {spread * 100:.2f}% > {MAX_SPREAD_PCT * 100:.2f}%"
            )
            return
        ask = quote.get("ask") if quote else None
        limit_price = round(
            ask * (1 + QUOTE_BUFFER_PCT) if ask else ref_price * (1 + LIMIT_SLIPPAGE_PCT), 2
        )

        stop_price = round(rng.mid, 2)
        risk_per_share = limit_price - stop_price
        if risk_per_share <= 0:
            return
        shares = int(RISK_PER_TRADE / risk_per_share)
        shares = min(shares, int(MAX_NOTIONAL / limit_price))
        if shares < 1:
            log(
                f"[{symbol}] skip: risk/share {risk_per_share:.2f} too large for ${RISK_PER_TRADE} risk"
            )
            self._burn(symbol)
            return

        # One attempt per symbol per day, win or lose — mark before placing so a
        # partial/failed entry can't retry into a fading breakout.
        self._burn(symbol)
        log(
            f"[{symbol}] ORB BUY {shares} @ {limit_price:.2f} (stop {stop_price:.2f}, "
            f"risk/share {risk_per_share:.2f})"
        )
        # Entry and protective stop go out as one bracket: the stop is live
        # at IB the instant the breakout fills.
        result = await self.backend.buy_with_stop(symbol, shares, limit_price, stop_price)
        if result is None:
            return
        filled = result["filled"]
        if filled <= 0:
            log(f"[{symbol}] entry did not fill ({result.get('status')})")
            return

        fill_price = float(result.get("avgFillPrice") or limit_price)
        stop_id = result["stopOrderId"]
        log(f"[{symbol}] filled {filled} @ {fill_price:.2f} | stop @ {stop_price:.2f}")
        self.active[symbol] = ActivePosition(
            symbol=symbol,
            shares=filled,
            entry_price=fill_price,
            stop_price=stop_price,
            entry_time=now_ny(),
            last_market_price=fill_price,
            hard_stop_id=stop_id,
        )

    # --- position management ---

    async def _monitor(self, positions: dict[str, dict]) -> None:
        for symbol, pos in list(self.active.items()):
            port = positions.get(symbol)
            if port is None or (port.get("position") or 0) == 0:
                if (now_ny() - pos.entry_time).total_seconds() < ENTRY_SETTLE_SECONDS:
                    continue
                await self._handle_exit(symbol, pos)
                continue

            market_price = float(port.get("marketPrice") or 0.0)
            if market_price <= 0:
                continue
            pos.last_market_price = market_price
            r_multiple = (market_price - pos.entry_price) / pos.r_per_share

            level = pos.breakeven_price if pos.breakeven_moved else pos.stop_price
            if await self.backend.stop_failed(symbol, 1, level, market_price):
                await self._flatten(symbol, pos)
                continue
            if pos.trailing_placed:
                continue
            if r_multiple >= TRAIL_AT_R:
                await self._graduate_to_trailing(pos, r_multiple)
            elif r_multiple >= BREAKEVEN_AT_R and not pos.breakeven_moved:
                await self._ratchet_to_breakeven(pos, r_multiple)

    @order_work
    async def _ratchet_to_breakeven(self, pos: ActivePosition, r_multiple: float) -> None:
        # Break-even after ALL costs (both commissions, the exit's half-spread,
        # slippage), not the raw entry: a stop there would lose the fees.
        stop_price = breakeven_stop(
            pos.entry_price, 1, pos.shares, half_spread(await self.backend.quote(pos.symbol))
        )
        if pos.last_market_price and stop_price >= pos.last_market_price:
            return  # not past the costs yet: keep the current stop, retry next pass
        # Cancel-then-place (brief unprotected window) — two live SELL stops
        # would over-sell.
        if not await self._cancel_for_replace(pos, pos.hard_stop_id):
            return
        pos.hard_stop_id = None
        new_id = await self.backend.place_stop(pos.symbol, pos.shares, stop_price)
        if new_id is None:
            fallback = pos.stop_price
            pos.hard_stop_id = await self.backend.place_stop(pos.symbol, pos.shares, fallback)
            log(f"[{pos.symbol}] breakeven ratchet failed; re-armed stop @ {fallback:.2f}")
            return
        pos.hard_stop_id = new_id
        pos.breakeven_moved, pos.breakeven_price = True, stop_price
        log(f"[{pos.symbol}] +{r_multiple:.1f}R -> stop ratcheted to breakeven @ {stop_price:.2f}")

    async def _cancel_for_replace(self, pos: ActivePosition, order_id: int | None) -> bool:
        """Cancel the stop about to be replaced; True once IB confirmed it ended unfilled. Not
        confirmed = still working, and filled = the position changed: nothing is replaced this
        pass (a break-even stop placed after the old stop filled would open a short)."""
        outcome = await self.backend.cancel_confirmed(order_id, pos.symbol, pos.shares)
        if outcome != "done":
            log(f"[{pos.symbol}] stop {order_id} cancel {outcome}: not replaced this pass")
        return outcome == "done"

    @order_work
    async def _graduate_to_trailing(self, pos: ActivePosition, r_multiple: float) -> None:
        # Trail width = one R expressed as a percent of price, clamped sane.
        trail_pct = min(
            max(pos.r_per_share / pos.entry_price * 100.0, TRAIL_MIN_PCT), TRAIL_MAX_PCT
        )
        if not await self._cancel_for_replace(pos, pos.hard_stop_id):
            return
        pos.hard_stop_id = None
        trail_id = await self.backend.place_trailing(pos.symbol, pos.shares, round(trail_pct, 2))
        if trail_id is None:
            pos.hard_stop_id = await self.backend.place_stop(
                pos.symbol,
                pos.shares,
                pos.breakeven_price or breakeven_stop(pos.entry_price, 1, pos.shares),
            )
            log(f"[{pos.symbol}] trailing placement failed; re-armed breakeven stop")
            return
        pos.trailing_id = trail_id
        pos.trailing_placed = True
        log(f"[{pos.symbol}] +{r_multiple:.1f}R -> trailing {trail_pct:.2f}% placed")

    async def _refresh_daily_pnl(self) -> None:
        """Read today's realized P&L from the fills (after fees, survives a
        restart). Until a closing fill's commission report arrives it reads 0,
        so the lower of that and this run's own estimate is kept: the loss
        limit is never later than either says. A failed read retries next cycle."""
        execs = await self.backend.executions()
        if execs is None:
            return
        real = fills.realized_today(execs, ORDER_REF, now_ny())
        self.daily_pnl = min(real, self._estimated_pnl)
        if self._pnl_stale:
            log(f"daily P&L from fills: {real:+.2f} (limit {DAILY_LOSS_LIMIT:+.0f})")
        self._pnl_stale = False

    async def _handle_exit(self, symbol: str, pos: ActivePosition) -> None:
        # The exit fills' price when they are there; else an estimate (the last position
        # price seen), which a stop filling through it can miss by dollars (12-03: AMD's
        # break-even stop filled 1.75 under the 484.36 seen). A 15:55 close just sent fills a
        # moment later: its fills are waited for a few seconds (12-08: ADBE's was booked at
        # 219.83, the last price seen, while it filled at 220.30).
        filled = await fills.read_exit_fill(
            self.backend.executions, symbol, ORDER_REF, "SLD", pos.shares, pos.entry_time
        )
        exit_price = filled or pos.last_market_price or pos.entry_price
        realized = (exit_price - pos.entry_price) * pos.shares
        self._estimated_pnl += realized
        self.daily_pnl = min(self.daily_pnl + realized, self._estimated_pnl)
        self._pnl_stale = True
        how = f"@ {exit_price:.2f} (fills)" if filled else f"~@ {exit_price:.2f} est."
        log(
            f"[{symbol}] exited {how} realized={realized:+.2f} before fees"
            f" | dailyPnL~{self.daily_pnl:+.2f}"
        )
        await self.backend.cancel(pos.hard_stop_id)
        await self.backend.cancel(pos.trailing_id)
        self.active.pop(symbol, None)

    @order_work
    async def _flatten_all(self) -> None:
        if not self.active:
            return
        log(f"end-of-day flatten: closing {len(self.active)} position(s)")
        for symbol, pos in list(self.active.items()):
            await self._flatten(symbol, pos)

    @order_work
    async def _flatten(self, symbol: str, pos: ActivePosition) -> None:
        await self.backend.cancel(pos.hard_stop_id)
        await self.backend.cancel(pos.trailing_id)
        pos.hard_stop_id = None
        pos.trailing_id = None
        # Read the quote first: the backend stamps an order's arrival quote only from a
        # line already streaming (app/core/arrivals.py), and at 15:55 most of these names
        # have none, so 4 of the 5 end-of-day closes of 11-30..12-04 went out unmeasured by
        # `execq` (the fifth, NVDA, is one the Quote Recorder streams). The read only measures: the close goes out whatever it returns.
        await self.backend.quote(symbol)
        if await self._close(symbol, pos):
            await self._handle_exit(symbol, pos)

    async def _close(self, symbol: str, pos: ActivePosition) -> bool:
        """Close ``symbol`` (its stop and trail already cancelled). A close that fails puts a stop
        back at once: the cycle stops running at 16:00, so a 15:55 close that kept failing used to
        leave the position overnight with no stop. The next attempt cancels it again."""
        if await self.backend.close_symbol(symbol):
            return True
        if self.backend.close_found_flat(symbol):
            log(f"[{symbol}] EOD close {self.backend.close_outcome(symbol)}; will retry next tick")
            return False
        # The stop / trail cancelled just before the close can still be listed while its cancel is
        # on its way: never take that one over as the protection.
        listed = await self.backend.open_orders()
        if listed is None:
            # Unreadable: the stop just cancelled may still be working, and a second one next to
            # it could over-sell. The next tick (before the cycle ends at 16:00) tries again.
            log(f"[{symbol}] EOD close failed; open orders unreadable: no stop placed; "
                "will retry next tick")  # fmt: skip
            return False
        working = [
            o
            for o in listed
            if o.get("status") not in ("PendingCancel", "Cancelled", "ApiCancelled")
        ]
        kept = await self._adopt_exit_orders(pos, working)
        if kept is None:
            level = pos.breakeven_price if pos.breakeven_moved else pos.stop_price
            pos.hard_stop_id = await self.backend.place_stop(symbol, pos.shares, level)
            kept = f"stop re-armed @ {level:.2f}"
        log(f"[{symbol}] EOD close failed; {kept}; will retry next tick")
        return False

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt existing long positions in our universe so a restart doesn't
        double-buy; ensure each has exactly one protective order. The stop or
        trail this algo already has working is kept (a fresh one next to it
        would leave two live SELL stops: an over-sell into a short if both
        fire); extra ones are cancelled, keeping the most protective.

        Today's one-shots come back first: from the saved day state, and every
        symbol ORB bought today by the fills (the backstop when that file is
        missing or unreadable). Read here, before the first cycle, so the
        day's reset doesn't clear what this adds."""
        self._reset_day_if_needed()
        execs = await self.backend.executions()
        bought = fills.traded_today(execs or [], ORDER_REF, now_ny(), side="BOT")
        for symbol in sorted(bought - self.traded_today):
            log(f"[{symbol}] bought earlier today (fills): no second attempt")
            self._burn(symbol)
        positions = await self.backend.owned_positions()
        orders = (await self.backend.open_orders_answered()) if positions else []
        for symbol, item in positions.items():
            # A scan universe isn't known until 09:46, so every owned long is
            # adopted (the ledger holds only this algo's own fills).
            if (not UNIVERSE_SCAN and symbol not in SYMBOLS) or (item.get("position") or 0) <= 0:
                continue
            shares = int(item["position"])
            entry = float(item.get("avgCost") or item.get("marketPrice") or 0.0)
            if entry <= 0:
                continue
            pos = ActivePosition(
                symbol=symbol,
                shares=shares,
                entry_price=entry,
                stop_price=round(entry * 0.99, 2),  # R when the initial stop is unknown
                entry_time=now_ny(),
                last_market_price=float(item.get("marketPrice") or entry),
            )
            kept = await self._adopt_exit_orders(pos, orders)
            if kept is None:
                pos.hard_stop_id = await self.backend.place_stop(symbol, shares, pos.stop_price)
                kept = f"stop @ {pos.stop_price:.2f}"
            self.active[symbol] = pos
            self._burn(symbol)
            log(f"[{symbol}] adopted {shares} @ {entry:.2f}; {kept}")

    async def _adopt_exit_orders(self, pos: ActivePosition, orders: list[dict]) -> str | None:
        """Take over this algo's working SELL stop / trail on ``pos.symbol``
        (a trail first, else the highest stop) and cancel any others. Returns
        what was kept, or None when nothing is working."""
        mine = [
            o
            for o in orders
            if o.get("symbol") == pos.symbol
            and str(o.get("action", "")).upper() == "SELL"
            and o.get("orderRef") == ORDER_REF
            and str(o.get("orderType", "")).upper() in ("STP", "STP LMT", "TRAIL")
        ]
        if not mine:
            return None
        trails = [o for o in mine if str(o["orderType"]).upper() == "TRAIL"]
        keep = trails[0] if trails else max(mine, key=lambda o: float(o.get("auxPrice") or 0.0))
        for o in mine:
            if o is not keep:
                await self.backend.cancel(o.get("orderId"))
                log(f"[{pos.symbol}] cancelled duplicate exit order {o.get('orderId')}")
        if keep in trails:
            pos.trailing_id, pos.trailing_placed = keep.get("orderId"), True
            return f"existing trail {keep.get('orderId')}"
        price = float(keep.get("auxPrice") or 0.0)
        pos.hard_stop_id = keep.get("orderId")
        if price >= pos.entry_price:  # already ratcheted to break-even after costs
            pos.breakeven_moved, pos.breakeven_price = True, price
        elif price > 0:
            pos.stop_price = price  # the initial stop: R as entered
        return f"existing stop @ {price:.2f}"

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
        positions = await self.backend.positions() if need_positions else {}

        await self._monitor(positions)

        if not self._entry_window():
            return
        if self._pnl_stale:
            await self._refresh_daily_pnl()
        if self.daily_pnl <= DAILY_LOSS_LIMIT:
            return
        if len(self.active) >= MAX_CONCURRENT:
            return
        if UNIVERSE_SCAN and not await self._load_universe():
            return
        held = {s for s, p in positions.items() if (p.get("position") or 0) != 0}
        for symbol in self.universe:
            if len(self.active) >= MAX_CONCURRENT:
                break
            if symbol in self.active or symbol in held or symbol in self.traded_today:
                continue
            try:
                await self._check_breakout(symbol)
            except Exception as e:
                log(f"[{symbol}] breakout check error: {e}")

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        await self._flatten_all()

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        """A flatten that couldn't close: each long still held gets its stop back (the
        break-even one once ratcheted), or keeps the one still working."""
        out: dict[str, str | None] = {}
        for symbol, shares in held.items():
            pos = self.active.get(symbol)
            if pos is None or shares <= 0:
                out[symbol] = None
                continue
            level = pos.breakeven_price if pos.breakeven_moved else pos.stop_price
            out[symbol] = await self.backend.protect(symbol, int(shares), level, "SELL")
        return out

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | "
            + (
                f"universe=top {UNIVERSE_TOP} of {UNIVERSE_SCAN} at {UNIVERSE_AT:%H:%M} "
                if UNIVERSE_SCAN
                else f"symbols={','.join(SYMBOLS)} "
            )
            + f"risk/trade=${RISK_PER_TRADE} max_notional=${MAX_NOTIONAL} "
            f"ladder: BE@{BREAKEVEN_AT_R}R trail@{TRAIL_AT_R}R"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    run_algo(OpeningRangeBreakoutAlgo(), log)


if __name__ == "__main__":
    main()
