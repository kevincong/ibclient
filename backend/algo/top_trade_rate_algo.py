"""Top Trade Rate algo.

Polls IBKR's TOP_TRADE_RATE scanner, applies entry filters, opens guarded
long positions, and graduates them to a trailing stop once they've earned
a profit cushion.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP, so it never
competes with the backend/UI for the market-data session.

Run (backend must be up):
    python backend/algo/top_trade_rate_algo.py
"""

import asyncio
import os
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

import run_logger


BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8000")

# Cadence
POLL_INTERVAL_SECONDS = 60       # scanner refresh
MONITOR_INTERVAL_SECONDS = 5     # P&L / exit monitor
ENTRY_SETTLE_SECONDS = 15        # grace after a fill before the monitor may treat a position as
                                 # "gone" — the backend's /positions/ can lag a just-filled order

# Entry filters
MIN_PRICE = 1.0
MIN_SHARES = 1                    # 1 share is fine; this only guards against 0 (price > notional)
MAX_PENDING = 100                # FIFO cap on the pending entry queue (oldest evicted)
TARGET_NOTIONAL = 750.0          # midpoint of $500–$1000
LIMIT_SLIPPAGE_PCT = 0.005       # fallback limit buffer when no live bid/ask
QUOTE_BUFFER_PCT = 0.001         # buffer past the ask when pricing off the live quote
MAX_SPREAD_PCT = 0.004           # skip entries when spread/mid > 0.4% — the round-trip
                                 # cost would eat most of the 1.5% profit trigger

# Trend / momentum signal (computed on 1-min closes).
# IBKR's reqHistoricalData returns nothing for a "600 S" duration, so request a
# reliable window and keep only the most recent TREND_WINDOW_BARS for the signal.
TREND_DURATION = "3600 S"        # 1h request (IBKR-friendly); sliced below
TREND_BAR_SIZE = "1 min"
TREND_WINDOW_BARS = 30           # bars used for the indicators (~30 min of 1-min bars)

EMA_FAST = 9                     # fast EMA (~9 min)
EMA_SLOW = 21                    # slow EMA (~21 min)
RSI_PERIOD = 14
RSI_MIN = 50.0                   # require bullish momentum...
RSI_MAX = 85.0                   # ...but skip true blow-off tops
ROC_LOOKBACK = 5                 # bars (~5 min) for rate-of-change
ROC_THRESHOLD = 0.002            # >=0.2% move over the lookback to confirm

# Ranking & quality gate — entry requires a genuine uptrend (EMA stack aligned,
# above VWAP, bullish RSI, positive ROC); eligible candidates are then scored and
# entered best-first when the composite clears MIN_SCORE.
ACTIVITY_WEIGHT = 0.3            # scanner trade-rate rank
TREND_WEIGHT = 0.4              # EMA fast/slow separation (trend strength)
MOMENTUM_WEIGHT = 0.3          # rate-of-change strength
EMA_SEP_SCALE = 0.004          # 0.4% fast/slow EMA separation saturates trend score
ROC_SCALE = 0.006              # 0.6% ROC saturates the momentum score
MIN_SCORE = 0.45               # composite quality threshold to enter

# Risk
HARD_STOP_PCT = 0.015            # initial stop at -1.5%
BREAKEVEN_TRIGGER_PCT = 0.008    # ratchet the hard stop to entry at +0.8% — turns
                                 # would-be -1.5% losers that first showed profit
                                 # into scratches, before the +1.5% trail kicks in
PROFIT_TRIGGER_PCT = 0.015       # graduate to a trailing stop at +1.5% unrealized
# Dynamic trail: the more a winner runs, the wider the trail. Small gains are
# banked on a tight 1% trail (which, being < the 1.5% trigger, starts ~+0.5%
# above entry and only ratchets up), while genuine runners get progressively
# more room. (min_profit_pct, trail_pct), ascending; applied widen-only so the
# trail never tightens once placed.
TRAIL_TIERS = [
    (0.015, 1.0),                # +1.5%: 1.0% trail (locks ~+0.5%)
    (0.03,  1.5),                # +3%:   1.5%
    (0.05,  2.0),                # +5%:   2.0%
    (0.08,  3.0),                # +8%:   3.0%
    (0.12,  4.0),                # +12%:  4.0%
]
DAILY_LOSS_LIMIT = -30.0         # halt new entries once realized P&L is below this
COOLDOWN_MINUTES = 30
# Time stop: momentum that hasn't shown up within the window is dead capital —
# it pays opportunity cost all day and tends to get dumped flat (or worse) at
# the EOD flatten anyway. Exits positions still below STALL_MAX_PNL_PCT and not
# yet graduated to a trailing stop.
STALL_EXIT_MINUTES = 45
STALL_MAX_PNL_PCT = 0.005
NO_ENTRY_BEFORE_CLOSE_MINUTES = 15
FLATTEN_BEFORE_CLOSE_MINUTES = 5   # liquidate all open positions ~3:55 PM ET, before the close

# Trading hours (regular US session)
NY = ZoneInfo("America/New_York")
RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)


@dataclass
class ActivePosition:
    symbol: str
    shares: int
    entry_price: float
    entry_time: datetime
    last_market_price: float = 0.0
    hard_stop_id: Optional[int] = None
    trailing_id: Optional[int] = None
    trailing_placed: bool = False
    trail_pct: float = 0.0           # currently-placed trail width; widened as profit grows
    breakeven_moved: bool = False    # hard stop already ratcheted to entry price


@dataclass
class TrendMetrics:
    passes: bool        # genuine uptrend (EMA aligned & rising, above VWAP, RSI ok, +ROC)
    vwap_dist: float    # fractional distance of last close above VWAP
    momentum: float     # rate-of-change over ROC_LOOKBACK bars
    ema_sep: float      # (ema_fast - ema_slow) / ema_slow — trend strength
    rsi: float          # Wilder RSI of the close series


@dataclass
class Candidate:
    symbol: str
    price: float
    shares: int
    score: float
    activity: float
    trend: float


def now_ny() -> datetime:
    return datetime.now(NY)


def log(msg: str) -> None:
    line = f"[{now_ny().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    run_logger.write_line("top_trade_rate", line)


def ema(values: list[float], period: int) -> float:
    k = 2 / (period + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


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


class TopTradeRateAlgo:
    def __init__(self) -> None:
        self.http = httpx.AsyncClient(base_url=BACKEND_URL, timeout=30.0)
        # Insertion-ordered FIFO set of symbols awaiting an entry; oldest evicted
        # once it grows past MAX_PENDING.
        self.potential_trading_list: "OrderedDict[str, None]" = OrderedDict()
        self.active_positions: dict[str, ActivePosition] = {}
        self.cooldowns: dict[str, datetime] = {}
        self.daily_pnl: float = 0.0
        self._pnl_date = None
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

    async def fetch_top_trade_rate(self, limit: int = 20) -> list[str]:
        data = await self._get("/watchlist/top-trade-rate", params={"limit": limit})
        if not data:
            return []
        return list(dict.fromkeys(data.get("symbols", [])))

    async def _get_price(self, symbol: str) -> Optional[float]:
        data = await self._get(f"/market/price/{symbol}")
        if not data or not data.get("success"):
            return None
        price = data["data"].get("price")
        return float(price) if price and price > 0 else None

    async def _get_quote(self, symbol: str) -> Optional[dict]:
        """Live bid/ask/last from the backend; None when unavailable."""
        data = await self._get(f"/market/quote/{symbol}")
        if data and data.get("success"):
            return data.get("data")
        return None

    async def _positions(self) -> dict[str, dict]:
        data = await self._get("/positions/")
        if not data or not data.get("success"):
            return {}
        return {p["symbol"]: p for p in data.get("data", [])}

    async def _open_orders(self) -> list[dict]:
        data = await self._get("/orders/open")
        if not data or not data.get("success"):
            return []
        return data.get("data", [])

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

    async def _close_all(self) -> bool:
        resp = await self._post("/positions/close-all")
        return bool(resp and resp.get("success"))

    async def _close_symbol(self, symbol: str) -> bool:
        resp = await self._post(f"/positions/close/{symbol}")
        return bool(resp and resp.get("success"))

    # --- gating ---

    def _is_rth(self) -> bool:
        now = now_ny()
        if now.weekday() >= 5:
            return False
        return RTH_OPEN <= now.time() <= RTH_CLOSE

    def _too_close_to_close(self) -> bool:
        now = now_ny()
        close_dt = now.replace(
            hour=RTH_CLOSE.hour, minute=RTH_CLOSE.minute, second=0, microsecond=0
        )
        return now >= close_dt - timedelta(minutes=NO_ENTRY_BEFORE_CLOSE_MINUTES)

    def _time_to_flatten(self) -> bool:
        """True during the end-of-day liquidation window (~3:55–4:00 PM ET)."""
        now = now_ny()
        if now.weekday() >= 5:
            return False
        close_dt = now.replace(
            hour=RTH_CLOSE.hour, minute=RTH_CLOSE.minute, second=0, microsecond=0
        )
        return close_dt - timedelta(minutes=FLATTEN_BEFORE_CLOSE_MINUTES) <= now < close_dt

    def _in_cooldown(self, symbol: str) -> bool:
        exit_time = self.cooldowns.get(symbol)
        if not exit_time:
            return False
        return now_ny() < exit_time + timedelta(minutes=COOLDOWN_MINUTES)

    def _reset_daily_pnl_if_needed(self) -> None:
        today = now_ny().date()
        if self._pnl_date != today:
            self._pnl_date = today
            self.daily_pnl = 0.0
            log("daily P&L reset")

    # --- signal helpers ---

    async def _trend_metrics(self, symbol: str) -> Optional[TrendMetrics]:
        data = await self._get(
            f"/market/history/{symbol}",
            params={"bar_size": TREND_BAR_SIZE, "duration": TREND_DURATION, "use_rth": "true"},
        )
        if not data or not data.get("success"):
            return None
        bars = data.get("data", [])
        bars = bars[-TREND_WINDOW_BARS:]  # most-recent window for the signal
        closes = [b["close"] for b in bars if b.get("close")]
        if len(closes) < EMA_SLOW + 1:
            return None
        total_vol = sum(b["volume"] for b in bars if b.get("volume"))
        if total_vol <= 0:
            return None

        vwap = (
            sum(((b["high"] + b["low"] + b["close"]) / 3.0) * b["volume"] for b in bars if b.get("volume"))
            / total_vol
        )
        last = closes[-1]
        ema_fast = ema(closes, EMA_FAST)
        ema_slow = ema(closes, EMA_SLOW)
        rsi_val = rsi(closes, RSI_PERIOD)
        ref = closes[-1 - ROC_LOOKBACK]
        roc = (last - ref) / ref if ref else 0.0
        vwap_dist = (last - vwap) / vwap if vwap else 0.0
        ema_sep = (ema_fast - ema_slow) / ema_slow if ema_slow else 0.0

        # Genuine uptrend: EMA stack aligned (fast above slow), price above VWAP,
        # bullish (not blow-off) RSI, and positive short-term rate-of-change. No
        # established-trend requirement, so fresh breakouts still qualify.
        passes = (
            ema_fast > ema_slow
            and last > vwap
            and RSI_MIN <= rsi_val <= RSI_MAX
            and roc >= ROC_THRESHOLD
        )
        return TrendMetrics(
            passes=passes, vwap_dist=vwap_dist, momentum=roc, ema_sep=ema_sep, rsi=rsi_val
        )

    async def _held_symbols(self) -> set[str]:
        """Symbols with a live broker position (any client), to block re-entry."""
        return {sym for sym, p in (await self._positions()).items() if (p.get("position") or 0) != 0}

    # --- startup reconciliation ---

    async def _reconcile_existing_positions(self) -> None:
        """Adopt any long positions that already exist at the broker so we don't
        double-buy on restart, and ensure each has a protective stop."""
        positions = await self._positions()
        open_orders = await self._open_orders()

        for symbol, item in positions.items():
            if (item.get("position") or 0) <= 0:  # manage longs only
                continue
            shares = int(item["position"])
            entry = float(item.get("avgCost") or item.get("marketPrice") or 0.0)

            stop = next(
                (
                    o for o in open_orders
                    if o["symbol"] == symbol
                    and o["action"] == "SELL"
                    and o["orderType"] in ("STP", "TRAIL")
                ),
                None,
            )
            is_trail = bool(stop and stop["orderType"] == "TRAIL")
            pos = ActivePosition(
                symbol=symbol,
                shares=shares,
                entry_price=entry,
                entry_time=now_ny(),
                last_market_price=float(item.get("marketPrice") or entry),
                hard_stop_id=stop["orderId"] if (stop and not is_trail) else None,
                trailing_id=stop["orderId"] if is_trail else None,
                trailing_placed=is_trail,
                # Treat an adopted trail as already at the widest tier so we leave
                # its (unknown) trail width alone rather than re-placing it.
                trail_pct=TRAIL_TIERS[-1][1] if is_trail else 0.0,
            )

            if stop is None and entry > 0:
                stop_price = round(entry * (1 - HARD_STOP_PCT), 2)
                pos.hard_stop_id = await self._place_stop(symbol, shares, stop_price)
                log(f"[{symbol}] adopted {shares} @ {entry:.2f}; placed missing hard stop @ {stop_price:.2f}")
            else:
                kind = "trailing" if is_trail else "stop"
                log(f"[{symbol}] adopted {shares} @ {entry:.2f}; existing {kind} order")

            self.active_positions[symbol] = pos

    # --- entry flow ---

    def _queue_candidate(self, symbol: str) -> None:
        """Append a symbol to the FIFO pending queue, evicting the oldest once it
        exceeds MAX_PENDING. Existing entries keep their position."""
        if symbol in self.potential_trading_list:
            return
        self.potential_trading_list[symbol] = None
        while len(self.potential_trading_list) > MAX_PENDING:
            self.potential_trading_list.popitem(last=False)  # evict oldest (FIFO)

    async def evaluate_candidates(self, symbols: list[str]) -> None:
        # Scanner returns rows ranked by trade rate (index 0 = most active).
        rank = {s: i for i, s in enumerate(symbols)}
        n = max(len(symbols), 1)
        held = await self._held_symbols()
        log(f"scanner watchlist ({len(symbols)}): {', '.join(symbols) if symbols else '(empty)'}")
        for s in symbols:
            if s not in self.active_positions and s not in held:
                self._queue_candidate(s)
        log(
            f"pending entry list ({len(self.potential_trading_list)}): "
            f"{', '.join(sorted(self.potential_trading_list)) or '(none)'} | "
            f"held={', '.join(sorted(held)) or '(none)'} active={len(self.active_positions)}"
        )

        if not self._is_rth():
            log("entries paused: outside RTH")
            return
        if self._too_close_to_close():
            log("entries paused: within no-entry window before close")
            return
        if self.daily_pnl <= DAILY_LOSS_LIMIT:
            log(f"entries paused: daily loss limit reached ({self.daily_pnl:+.2f} <= {DAILY_LOSS_LIMIT})")
            return

        # Score every eligible candidate, then enter the best ones first.
        scored: list[Candidate] = []
        for symbol in list(self.potential_trading_list):
            if symbol in self.active_positions or symbol in held:
                self.potential_trading_list.pop(symbol, None)
                continue
            if self._in_cooldown(symbol):
                continue
            try:
                cand = await self._score_candidate(symbol, rank, n)
            except Exception as e:
                log(f"[{symbol}] score error: {e}")
                continue
            if cand is not None:
                scored.append(cand)

        scored.sort(key=lambda c: c.score, reverse=True)
        if scored:
            top = ", ".join(f"{c.symbol}:{c.score:.2f}" for c in scored[:5])
            log(f"ranked candidates: {top}")

        for cand in scored:
            if cand.symbol in self.active_positions or cand.symbol in await self._held_symbols():
                self.potential_trading_list.pop(cand.symbol, None)
                continue
            await self._open_position(cand.symbol, cand.shares, cand.price)
            self.potential_trading_list.pop(cand.symbol, None)

    async def _score_candidate(
        self, symbol: str, rank: dict[str, int], n: int
    ) -> Optional[Candidate]:
        """Price/size/trend filter a symbol and, if it clears the quality gate,
        return a scored Candidate. Returns None to skip (and drops from the
        potential list only on hard disqualifiers like price/size)."""
        price = await self._get_price(symbol)
        if price is None:
            log(f"[{symbol}] skip: no price")
            return None
        if price < MIN_PRICE:
            log(f"[{symbol}] drop: price {price:.2f} < MIN_PRICE {MIN_PRICE}")
            self.potential_trading_list.pop(symbol, None)
            return None

        shares = int(TARGET_NOTIONAL // price)
        if shares < MIN_SHARES:
            log(f"[{symbol}] drop: {shares} shares < MIN_SHARES {MIN_SHARES} @ {price:.2f}")
            self.potential_trading_list.pop(symbol, None)
            return None

        trend = await self._trend_metrics(symbol)
        if trend is None:
            log(f"[{symbol}] skip: not enough bars for signal")
            return None
        if not trend.passes:
            log(
                f"[{symbol}] skip: no uptrend "
                f"(ema_sep={trend.ema_sep*100:.2f}% rsi={trend.rsi:.0f} "
                f"roc={trend.momentum*100:.2f}% vwap_dist={trend.vwap_dist*100:.2f}%)"
            )
            return None  # leave on list — trend may form on a later poll

        # Composite score in [0, 1]: scanner activity + trend strength + momentum.
        activity = 1.0 - rank.get(symbol, n) / n
        trend_score = min(max(trend.ema_sep / EMA_SEP_SCALE, 0.0), 1.0)
        mom_score = min(max(trend.momentum / ROC_SCALE, 0.0), 1.0)
        score = (
            ACTIVITY_WEIGHT * activity
            + TREND_WEIGHT * trend_score
            + MOMENTUM_WEIGHT * mom_score
        )
        if score < MIN_SCORE:
            log(f"[{symbol}] skip: score {score:.2f} < MIN_SCORE {MIN_SCORE}")
            return None

        return Candidate(
            symbol=symbol,
            price=price,
            shares=shares,
            score=score,
            activity=activity,
            trend=trend_score,
        )

    async def _open_position(self, symbol: str, shares: int, ref_price: float) -> None:
        # Price the entry off the live ask (crossing the touch fills
        # deterministically); fall back to last-price + slippage buffer. A book
        # wider than MAX_SPREAD_PCT is a hard skip — the round-trip cost there
        # eats most of the profit trigger.
        quote = await self._get_quote(symbol)
        spread = quote.get("spread_pct") if quote else None
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(f"[{symbol}] entry skipped: spread {spread*100:.2f}% > {MAX_SPREAD_PCT*100:.2f}%")
            return
        ask = quote.get("ask") if quote else None
        if ask:
            limit_price = round(ask * (1 + QUOTE_BUFFER_PCT), 2)
        else:
            limit_price = round(ref_price * (1 + LIMIT_SLIPPAGE_PCT), 2)
        log(f"[{symbol}] BUY {shares} marketable-limit @ {limit_price:.2f} (ref {ref_price:.2f})")
        result = await self._place_limit(symbol, "BUY", shares, limit_price)
        if result is None:
            log(f"[{symbol}] entry request failed")
            return

        filled = int(result.get("filled") or 0)
        order_id = result.get("orderId")
        if filled <= 0:
            log(f"[{symbol}] entry did not fill ({result.get('status')}); cancelling")
            await self._cancel(order_id)
            return

        if filled < shares:
            # Partial fill: cancel the remainder and manage what we got.
            await self._cancel(order_id)
            log(f"[{symbol}] partial fill {filled}/{shares}; managing filled shares")

        fill_price = float(result.get("avgFillPrice") or ref_price)
        stop_price = round(fill_price * (1 - HARD_STOP_PCT), 2)
        hard_stop_id = await self._place_stop(symbol, filled, stop_price)
        log(f"[{symbol}] filled {filled} @ {fill_price:.2f} | hard stop @ {stop_price:.2f}")

        self.active_positions[symbol] = ActivePosition(
            symbol=symbol,
            shares=filled,
            entry_price=fill_price,
            entry_time=now_ny(),
            last_market_price=fill_price,
            hard_stop_id=hard_stop_id,
        )

    # --- position monitoring ---

    async def _flatten_all(self) -> None:
        """End-of-day liquidation: cancel our protective stops then market-close
        every open position via the backend's close-all endpoint. Idempotent —
        re-checks the broker each tick and stops once flat."""
        positions = await self._positions()
        open_syms = [s for s, p in positions.items() if (p.get("position") or 0) != 0]
        if not open_syms:
            # Already flat; reconcile our tracking and we're done for the day.
            for symbol, pos in list(self.active_positions.items()):
                await self._handle_exit(symbol, pos)
            return

        # Cancel our protective stops first so the closing market orders don't
        # collide with live SELL stops (which would oversell).
        for pos in self.active_positions.values():
            await self._cancel(pos.hard_stop_id)
            await self._cancel(pos.trailing_id)
            pos.hard_stop_id = None
            pos.trailing_id = None

        log(f"end-of-day flatten: closing {len(open_syms)} open position(s) via close-all")
        if not await self._close_all():
            log("end-of-day close-all failed; will retry next tick")
            return

        for symbol, pos in list(self.active_positions.items()):
            await self._handle_exit(symbol, pos)

    async def monitor_positions(self) -> None:
        self._reset_daily_pnl_if_needed()
        if self._time_to_flatten():
            await self._flatten_all()
            return
        portfolio_by_symbol = await self._positions()

        for symbol, pos in list(self.active_positions.items()):
            port = portfolio_by_symbol.get(symbol)

            if port is None or (port.get("position") or 0) == 0:
                # A just-filled position can be absent from /positions/ for a tick
                # or two. Don't flag it "gone" (which cancels its stop and abandons
                # the position) until it has had time to settle at the broker.
                if (now_ny() - pos.entry_time).total_seconds() < ENTRY_SETTLE_SECONDS:
                    continue
                await self._handle_exit(symbol, pos)
                continue

            market_price = float(port.get("marketPrice") or 0.0)
            if market_price > 0:
                pos.last_market_price = market_price
            if market_price <= 0:
                continue

            # P&L from our recorded entry, not IBKR's blended avg cost.
            unrealized = (market_price - pos.entry_price) * pos.shares
            entry_notional = pos.entry_price * pos.shares
            if entry_notional <= 0:
                continue
            pnl_pct = unrealized / entry_notional

            if not pos.trailing_placed:
                if pnl_pct >= PROFIT_TRIGGER_PCT:
                    await self._graduate_to_trailing(pos, unrealized, pnl_pct)
                elif pnl_pct >= BREAKEVEN_TRIGGER_PCT and not pos.breakeven_moved:
                    await self._ratchet_to_breakeven(pos, pnl_pct)
                elif await self._is_stalled(pos, pnl_pct):
                    await self._exit_stalled(symbol, pos, pnl_pct)
            else:
                # Already trailing: widen the trail as the winner runs further.
                await self._maybe_widen_trail(pos, pnl_pct)

    async def _handle_exit(self, symbol: str, pos: ActivePosition) -> None:
        # No fills endpoint over HTTP; approximate exit at the last observed price.
        exit_price = pos.last_market_price or pos.entry_price
        realized = (exit_price - pos.entry_price) * pos.shares
        self.daily_pnl += realized
        self.cooldowns[symbol] = now_ny()
        log(f"[{symbol}] exited ~@ {exit_price:.2f} realized={realized:+.2f} | dailyPnL={self.daily_pnl:+.2f}")

        # Best-effort cleanup of any still-live protective orders.
        await self._cancel(pos.hard_stop_id)
        await self._cancel(pos.trailing_id)
        self.potential_trading_list.pop(symbol, None)
        self.active_positions.pop(symbol, None)

    async def _ratchet_to_breakeven(self, pos: ActivePosition, pnl_pct: float) -> None:
        """At +BREAKEVEN_TRIGGER_PCT, replace the -1.5% hard stop with one at the
        entry price. From here the trade's worst case is a scratch instead of a
        full loss — the single cheapest way to improve expectancy per trade.
        Cancel-then-place (brief unprotected window), same as graduation — two
        live SELL stops would over-sell."""
        stop_price = round(pos.entry_price, 2)
        await self._cancel(pos.hard_stop_id)
        pos.hard_stop_id = None
        new_id = await self._place_stop(pos.symbol, pos.shares, stop_price)
        if new_id is None:
            # Never leave the position naked: re-arm the original stop level.
            fallback = round(pos.entry_price * (1 - HARD_STOP_PCT), 2)
            pos.hard_stop_id = await self._place_stop(pos.symbol, pos.shares, fallback)
            log(f"[{pos.symbol}] breakeven ratchet failed; re-armed stop @ {fallback:.2f}")
            return
        pos.hard_stop_id = new_id
        pos.breakeven_moved = True
        log(f"[{pos.symbol}] +{pnl_pct*100:.2f}% -> hard stop ratcheted to breakeven @ {stop_price:.2f}")

    async def _is_stalled(self, pos: ActivePosition, pnl_pct: float) -> bool:
        age_min = (now_ny() - pos.entry_time).total_seconds() / 60.0
        return age_min >= STALL_EXIT_MINUTES and pnl_pct < STALL_MAX_PNL_PCT

    async def _exit_stalled(self, symbol: str, pos: ActivePosition, pnl_pct: float) -> None:
        """Time stop: the momentum thesis expired without paying. Cancel our
        protective stop first (so the closing order can't collide with a live
        SELL stop and oversell), then flatten via the backend."""
        log(f"[{symbol}] stall exit: {STALL_EXIT_MINUTES}m old at {pnl_pct*100:+.2f}%")
        await self._cancel(pos.hard_stop_id)
        pos.hard_stop_id = None
        if not await self._close_symbol(symbol):
            log(f"[{symbol}] stall close failed; re-placing protective stop")
            stop_price = round(
                pos.entry_price if pos.breakeven_moved else pos.entry_price * (1 - HARD_STOP_PCT), 2
            )
            pos.hard_stop_id = await self._place_stop(symbol, pos.shares, stop_price)
            return
        await self._handle_exit(symbol, pos)

    @staticmethod
    def _trail_pct_for_profit(pnl_pct: float) -> float:
        """Widest trail whose profit threshold the position has reached."""
        trail = TRAIL_TIERS[0][1]
        for threshold, t in TRAIL_TIERS:
            if pnl_pct >= threshold:
                trail = t
        return trail

    async def _graduate_to_trailing(
        self, pos: ActivePosition, unrealized: float, pnl_pct: float
    ) -> None:
        # Cancel hard stop, then place trailing. Brief unprotected window is the
        # simplest safe transition (two live SELL stops would over-sell).
        await self._cancel(pos.hard_stop_id)
        pos.hard_stop_id = None

        trail = self._trail_pct_for_profit(pnl_pct)
        pos.trailing_id = await self._place_trailing(pos.symbol, pos.shares, trail)
        pos.trailing_placed = True
        pos.trail_pct = trail
        log(f"[{pos.symbol}] +{unrealized:.2f} ({pnl_pct*100:.2f}%) -> trailing {trail}% placed")

    async def _maybe_widen_trail(self, pos: ActivePosition, pnl_pct: float) -> None:
        """Widen-only dynamic trail: as the position runs into higher profit tiers,
        replace the trailing stop with a wider one so genuine runners get room.
        Never tightens, so it can't shrink the room or lower locked profit on a dip."""
        target = self._trail_pct_for_profit(pnl_pct)
        if target <= pos.trail_pct:
            return
        # Cancel-then-replace (brief unprotected window, same as graduation).
        await self._cancel(pos.trailing_id)
        new_id = await self._place_trailing(pos.symbol, pos.shares, target)
        if new_id is None:
            log(f"[{pos.symbol}] widen trail to {target}% failed; will retry next tick")
            pos.trailing_id = None
            return
        log(f"[{pos.symbol}] +{pnl_pct*100:.2f}% -> widen trail {pos.trail_pct:.1f}%->{target:.1f}%")
        pos.trailing_id = new_id
        pos.trail_pct = target

    # --- main loops ---

    async def _scan_loop(self) -> None:
        while self._running:
            try:
                if self._is_rth():
                    symbols = await self.fetch_top_trade_rate()
                    await self.evaluate_candidates(symbols)
            except Exception as e:
                log(f"scan loop error: {e}")
            await asyncio.sleep(POLL_INTERVAL_SECONDS)

    async def _monitor_loop(self) -> None:
        while self._running:
            try:
                await self.monitor_positions()
            except Exception as e:
                log(f"monitor loop error: {e}")
            await asyncio.sleep(MONITOR_INTERVAL_SECONDS)

    async def run(self) -> None:
        await self._reconcile_existing_positions()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | no position cap | "
            f"daily_loss_limit={DAILY_LOSS_LIMIT} target_notional={TARGET_NOTIONAL}"
        )
        # Scanning and monitoring run independently so a slow scan never starves
        # position monitoring.
        await asyncio.gather(self._scan_loop(), self._monitor_loop())


def main() -> None:
    algo = TopTradeRateAlgo()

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
