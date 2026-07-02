"""Opening Range Breakout (ORB) algo.

Classic intraday momentum strategy on a fixed list of liquid, high-beta
symbols: build each symbol's 9:30–9:45 opening range, then buy the first
volume-confirmed breakout above the range high. Risk is defined by the range
itself — the initial stop sits at the range midpoint, so position size is
derived from a fixed dollar risk per trade rather than a fixed notional.

Management mirrors the top-trade-rate algo's asymmetric ladder:
    +1R  -> hard stop ratchets to breakeven (worst case becomes a scratch)
    +2R  -> graduate to a trailing stop sized off the range (let it run)

Edges that make ORB pay are concentrated early — entries are only taken until
late morning, and everything is flattened before the close. One attempt per
symbol per day: a failed breakout is done, not re-tried into chop.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP, so it never
competes with the backend/UI for the market-data session.

Run (backend must be up):
    python backend/algo/opening_range_breakout_algo.py
"""

import asyncio
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

import run_logger


BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8000")

# Liquid, high-beta names where the opening range is well-defined and the
# spread is a rounding error relative to the range.
SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get("ORB_SYMBOLS", "TSLA,NVDA,AMD,META,QQQ,SPY").split(",")
    if s.strip()
]

# Cadence
CYCLE_SECONDS = 10

# Opening range definition (regular session, US Eastern)
NY = ZoneInfo("America/New_York")
RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)
OR_END = time(9, 45)             # 15-minute opening range
OR_MIN_BARS = 12                 # require most of the window's 1-min bars
ENTRY_CUTOFF = time(11, 30)      # ORB edge decays after late morning
FLATTEN_AT = time(15, 55)        # liquidate everything before the close

# Breakout confirmation
BREAKOUT_BUFFER_PCT = 0.0005     # close must clear the range high by 0.05%
VOLUME_MULT = 1.2                # breakout bar volume vs average OR bar volume
MIN_OR_RANGE_PCT = 0.0015        # <0.15% range: stop too tight, noise stops it out
MAX_OR_RANGE_PCT = 0.03          # >3% range: news candle, risk undefined

# Sizing / risk — size from dollar risk, not notional: shares = RISK / (entry-stop)
RISK_PER_TRADE = 15.0            # $ lost if the initial stop is hit
MAX_NOTIONAL = 1500.0            # hard cap regardless of how tight the stop is
MAX_CONCURRENT = 3
DAILY_LOSS_LIMIT = -40.0         # halt new entries once realized P&L is below this

# Execution
QUOTE_BUFFER_PCT = 0.001         # cross the touch by 0.1% (marketable limit)
LIMIT_SLIPPAGE_PCT = 0.003       # fallback buffer when no live bid/ask
MAX_SPREAD_PCT = 0.002           # skip entries when spread/mid > 0.2%

# Management ladder (multiples of R = entry - initial stop)
BREAKEVEN_AT_R = 1.0             # ratchet stop to entry at +1R
TRAIL_AT_R = 2.0                 # graduate to a trailing stop at +2R
TRAIL_MIN_PCT = 0.5              # trailing width clamp (percent of price)
TRAIL_MAX_PCT = 2.0

ENTRY_SETTLE_SECONDS = 15        # grace before treating a fresh fill as "gone"


def now_ny() -> datetime:
    return datetime.now(NY)


def log(msg: str) -> None:
    line = f"[{now_ny().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    run_logger.write_line("orb", line)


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
    stop_price: float                # initial stop (range mid)
    entry_time: datetime
    last_market_price: float = 0.0
    hard_stop_id: Optional[int] = None
    trailing_id: Optional[int] = None
    trailing_placed: bool = False
    breakeven_moved: bool = False

    @property
    def r_per_share(self) -> float:
        return max(self.entry_price - self.stop_price, 0.01)


class OpeningRangeBreakoutAlgo:
    def __init__(self) -> None:
        self.http = httpx.AsyncClient(base_url=BACKEND_URL, timeout=30.0)
        self.ranges: dict[str, OpeningRange] = {}
        self.active: dict[str, ActivePosition] = {}
        self.traded_today: set[str] = set()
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

    async def _today_bars(self, symbol: str) -> list[dict]:
        data = await self._get(
            f"/market/history/{symbol}",
            params={"bar_size": "1 min", "duration": "1 D", "use_rth": "true"},
        )
        if not data or not data.get("success"):
            return []
        today = now_ny().strftime("%Y%m%d")
        return [b for b in data.get("data", []) if str(b.get("date", "")).replace("-", "")[:8] == today]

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

    async def _place_trailing(self, symbol: str, shares: int, trailing_pct: float) -> Optional[int]:
        resp = await self._post("/orders/trailing-stop", {
            "symbol": symbol, "action": "SELL", "quantity": shares, "trailing_percent": trailing_pct,
        })
        return resp["data"].get("orderId") if resp and resp.get("success") else None

    async def _cancel(self, order_id: Optional[int]) -> None:
        if order_id is None:
            return
        await self._post(f"/orders/cancel/{order_id}")

    async def _close_symbol(self, symbol: str) -> bool:
        resp = await self._post(f"/positions/close/{symbol}")
        return bool(resp and resp.get("success"))

    # --- session gating ---

    def _is_rth(self) -> bool:
        now = now_ny()
        return now.weekday() < 5 and RTH_OPEN <= now.time() < RTH_CLOSE

    def _entry_window(self) -> bool:
        t = now_ny().time()
        return OR_END <= t < ENTRY_CUTOFF

    def _time_to_flatten(self) -> bool:
        t = now_ny().time()
        return FLATTEN_AT <= t < RTH_CLOSE

    def _reset_day_if_needed(self) -> None:
        today = now_ny().date()
        if self._day != today:
            self._day = today
            self.ranges.clear()
            self.traded_today.clear()
            self.daily_pnl = 0.0
            log("new session: ranges/one-shots/daily P&L reset")

    # --- opening range ---

    async def _build_range(self, symbol: str) -> Optional[OpeningRange]:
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
            f"({range_pct*100:.2f}%) avg_vol={rng.avg_volume:.0f}"
        )
        if not (MIN_OR_RANGE_PCT <= range_pct <= MAX_OR_RANGE_PCT):
            log(f"[{symbol}] range outside tradable band; no trade today")
            self.traded_today.add(symbol)  # burn the one-shot: range won't change
        return rng

    # --- entries ---

    async def _check_breakout(self, symbol: str) -> None:
        rng = self.ranges.get(symbol)
        if rng is None:
            rng = await self._build_range(symbol)
            if rng is None:
                return
            self.ranges[symbol] = rng
        if symbol in self.traded_today:
            return

        bars = await self._today_bars(symbol)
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

    async def _open_position(self, symbol: str, rng: OpeningRange, ref_price: float) -> None:
        quote = await self._quote(symbol)
        spread = quote.get("spread_pct") if quote else None
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(f"[{symbol}] entry skipped: spread {spread*100:.2f}% > {MAX_SPREAD_PCT*100:.2f}%")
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
            log(f"[{symbol}] skip: risk/share {risk_per_share:.2f} too large for ${RISK_PER_TRADE} risk")
            self.traded_today.add(symbol)
            return

        # One attempt per symbol per day, win or lose — mark before placing so a
        # partial/failed entry can't retry into a fading breakout.
        self.traded_today.add(symbol)
        log(f"[{symbol}] ORB BUY {shares} @ {limit_price:.2f} (stop {stop_price:.2f}, "
            f"risk/share {risk_per_share:.2f})")
        result = await self._place_limit(symbol, "BUY", shares, limit_price)
        if result is None:
            return
        filled = int(result.get("filled") or 0)
        order_id = result.get("orderId")
        if filled < shares:
            await self._cancel(order_id)  # never leave a resting orphan
        if filled <= 0:
            log(f"[{symbol}] entry did not fill ({result.get('status')})")
            return

        fill_price = float(result.get("avgFillPrice") or limit_price)
        stop_id = await self._place_stop(symbol, filled, stop_price)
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

    async def _monitor(self) -> None:
        if not self.active:
            return
        positions = await self._positions()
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

            if pos.trailing_placed:
                continue
            if r_multiple >= TRAIL_AT_R:
                await self._graduate_to_trailing(pos, r_multiple)
            elif r_multiple >= BREAKEVEN_AT_R and not pos.breakeven_moved:
                await self._ratchet_to_breakeven(pos, r_multiple)

    async def _ratchet_to_breakeven(self, pos: ActivePosition, r_multiple: float) -> None:
        # Cancel-then-place (brief unprotected window) — two live SELL stops
        # would over-sell.
        await self._cancel(pos.hard_stop_id)
        pos.hard_stop_id = None
        stop_price = round(pos.entry_price, 2)
        new_id = await self._place_stop(pos.symbol, pos.shares, stop_price)
        if new_id is None:
            fallback = pos.stop_price
            pos.hard_stop_id = await self._place_stop(pos.symbol, pos.shares, fallback)
            log(f"[{pos.symbol}] breakeven ratchet failed; re-armed stop @ {fallback:.2f}")
            return
        pos.hard_stop_id = new_id
        pos.breakeven_moved = True
        log(f"[{pos.symbol}] +{r_multiple:.1f}R -> stop ratcheted to breakeven @ {stop_price:.2f}")

    async def _graduate_to_trailing(self, pos: ActivePosition, r_multiple: float) -> None:
        # Trail width = one R expressed as a percent of price, clamped sane.
        trail_pct = min(max(pos.r_per_share / pos.entry_price * 100.0, TRAIL_MIN_PCT), TRAIL_MAX_PCT)
        await self._cancel(pos.hard_stop_id)
        pos.hard_stop_id = None
        trail_id = await self._place_trailing(pos.symbol, pos.shares, round(trail_pct, 2))
        if trail_id is None:
            pos.hard_stop_id = await self._place_stop(
                pos.symbol, pos.shares, round(pos.entry_price, 2)
            )
            log(f"[{pos.symbol}] trailing placement failed; re-armed breakeven stop")
            return
        pos.trailing_id = trail_id
        pos.trailing_placed = True
        log(f"[{pos.symbol}] +{r_multiple:.1f}R -> trailing {trail_pct:.2f}% placed")

    async def _handle_exit(self, symbol: str, pos: ActivePosition) -> None:
        exit_price = pos.last_market_price or pos.entry_price
        realized = (exit_price - pos.entry_price) * pos.shares
        self.daily_pnl += realized
        log(f"[{symbol}] exited ~@ {exit_price:.2f} realized={realized:+.2f} | dailyPnL={self.daily_pnl:+.2f}")
        await self._cancel(pos.hard_stop_id)
        await self._cancel(pos.trailing_id)
        self.active.pop(symbol, None)

    async def _flatten_all(self) -> None:
        if not self.active:
            return
        log(f"end-of-day flatten: closing {len(self.active)} position(s)")
        for symbol, pos in list(self.active.items()):
            await self._cancel(pos.hard_stop_id)
            await self._cancel(pos.trailing_id)
            pos.hard_stop_id = None
            pos.trailing_id = None
            if await self._close_symbol(symbol):
                await self._handle_exit(symbol, pos)
            else:
                log(f"[{symbol}] EOD close failed; will retry next tick")

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt existing long positions in our universe so a restart doesn't
        double-buy; ensure each has a protective stop."""
        positions = await self._positions()
        for symbol, item in positions.items():
            if symbol not in SYMBOLS or (item.get("position") or 0) <= 0:
                continue
            shares = int(item["position"])
            entry = float(item.get("avgCost") or item.get("marketPrice") or 0.0)
            if entry <= 0:
                continue
            stop_price = round(entry * 0.99, 2)
            stop_id = await self._place_stop(symbol, shares, stop_price)
            self.active[symbol] = ActivePosition(
                symbol=symbol,
                shares=shares,
                entry_price=entry,
                stop_price=stop_price,
                entry_time=now_ny(),
                last_market_price=float(item.get("marketPrice") or entry),
                hard_stop_id=stop_id,
            )
            self.traded_today.add(symbol)
            log(f"[{symbol}] adopted {shares} @ {entry:.2f}; stop @ {stop_price:.2f}")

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
        if len(self.active) >= MAX_CONCURRENT:
            return
        held = {s for s, p in (await self._positions()).items() if (p.get("position") or 0) != 0}
        for symbol in SYMBOLS:
            if len(self.active) >= MAX_CONCURRENT:
                break
            if symbol in self.active or symbol in held or symbol in self.traded_today:
                continue
            try:
                await self._check_breakout(symbol)
            except Exception as e:
                log(f"[{symbol}] breakout check error: {e}")

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | symbols={','.join(SYMBOLS)} "
            f"risk/trade=${RISK_PER_TRADE} max_notional=${MAX_NOTIONAL} "
            f"ladder: BE@{BREAKEVEN_AT_R}R trail@{TRAIL_AT_R}R"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    algo = OpeningRangeBreakoutAlgo()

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
