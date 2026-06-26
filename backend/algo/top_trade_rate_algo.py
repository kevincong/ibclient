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
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import httpx


BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8000")

# Cadence
POLL_INTERVAL_SECONDS = 60       # scanner refresh
MONITOR_INTERVAL_SECONDS = 5     # P&L / exit monitor

# Entry filters — define the tradable price band $2–$150:
#   * MIN_PRICE floors it at $2. The 06-26 run showed the edge lives in cheap,
#     volatile names (IVF +136, AMC +40 were both <$2.50); a $5 floor would have
#     blocked the entire day's profit. Below $2 the spread (as a % of price) and
#     sub-$1 microstructure get pathological, so don't go lower.
#   * MIN_SHARES=5 with TARGET_NOTIONAL=750 caps price at ~$150. Above that the
#     position is 1–4 shares, where fixed slippage/spread dominates and every
#     such name on 06-26 (WDC 1sh, CBRS 4sh, AAPL/BE 2sh) lost or round-tripped.
MIN_PRICE = 2.0
MIN_SHARES = 5
TARGET_NOTIONAL = 750.0          # midpoint of $500–$1000
LIMIT_SLIPPAGE_PCT = 0.005       # marketable-limit buffer above reference price

# Trend filter
TREND_DURATION = "600 S"         # 10 minutes of 1-min bars
TREND_BAR_SIZE = "1 min"

# Ranking & quality gate — score eligible candidates, enter best-first, and only
# when the composite clears MIN_SCORE ("really worth it").
ACTIVITY_WEIGHT = 0.4            # weight of scanner trade-rate rank
TREND_WEIGHT = 0.6              # weight of trend strength (distance above VWAP)
TREND_SCALE = 0.01             # +1% above VWAP saturates the trend sub-score
MIN_VWAP_DISTANCE = 0.003       # must sit >=0.3% above VWAP to qualify
MIN_MOMENTUM = 0.0             # window return must be positive
MIN_SCORE = 0.5                # composite quality threshold to enter

# Risk
HARD_STOP_PCT = 0.015            # initial stop at -1.5%
PROFIT_TRIGGER_PCT = 0.015       # graduate to trailing at +1.5% unrealized
TRAILING_PCT = 3.0               # 3% trailing stop
# 6 is a middle ground: this strategy's winners are individually unpredictable
# and often lower-ranked (AMC/GENI came in below the top scores), so a tight cap
# of 3 starves them — but the uncapped 06-26 run sprawled to 17 names (~$12.7k
# exposure). 6 holds several runners while capping exposure near $4.5k.
MAX_CONCURRENT_POSITIONS = 6
DAILY_LOSS_LIMIT = -30.0         # halt new entries once realized P&L is below this
COOLDOWN_MINUTES = 30
NO_ENTRY_BEFORE_CLOSE_MINUTES = 15
# Grace before a just-opened position can be booked as an exit. The backend
# portfolio lags a fill by a second or two; without this, the monitor races the
# update and books a phantom +0.00 "exit" (06-26: AAPL/BHC/BE/VGZ), orphaning a
# real position while leaving its hard stop live.
MONITOR_GRACE_SECONDS = 20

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


@dataclass
class TrendMetrics:
    passes: bool        # basic uptrend: last close > VWAP and > previous high
    vwap_dist: float    # fractional distance of last close above VWAP
    momentum: float     # fractional return over the lookback window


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
    print(f"[{now_ny().strftime('%H:%M:%S')}] {msg}", flush=True)


class TopTradeRateAlgo:
    def __init__(self) -> None:
        self.http = httpx.AsyncClient(base_url=BACKEND_URL, timeout=30.0)
        self.potential_trading_list: set[str] = set()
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
        if not bars or len(bars) < 3:
            return None
        total_vol = sum(b["volume"] for b in bars if b.get("volume"))
        if total_vol <= 0:
            return None
        vwap = (
            sum(((b["high"] + b["low"] + b["close"]) / 3.0) * b["volume"] for b in bars if b.get("volume"))
            / total_vol
        )
        last, prev, first = bars[-1], bars[-2], bars[0]
        vwap_dist = (last["close"] - vwap) / vwap if vwap else 0.0
        momentum = (last["close"] - first["close"]) / first["close"] if first["close"] else 0.0
        passes = last["close"] > vwap and last["close"] > prev["high"]
        return TrendMetrics(passes=passes, vwap_dist=vwap_dist, momentum=momentum)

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

    async def evaluate_candidates(self, symbols: list[str]) -> None:
        # Scanner returns rows ranked by trade rate (index 0 = most active).
        rank = {s: i for i, s in enumerate(symbols)}
        n = max(len(symbols), 1)
        held = await self._held_symbols()
        for s in symbols:
            if s not in self.active_positions and s not in held:
                self.potential_trading_list.add(s)

        if not self._is_rth() or self._too_close_to_close():
            return
        if self.daily_pnl <= DAILY_LOSS_LIMIT:
            return
        if len(self.active_positions) >= MAX_CONCURRENT_POSITIONS:
            return

        # Score every eligible candidate, then enter the best ones first.
        scored: list[Candidate] = []
        for symbol in list(self.potential_trading_list):
            if symbol in self.active_positions or symbol in held:
                self.potential_trading_list.discard(symbol)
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
            if len(self.active_positions) >= MAX_CONCURRENT_POSITIONS:
                break
            if cand.symbol in self.active_positions or cand.symbol in await self._held_symbols():
                self.potential_trading_list.discard(cand.symbol)
                continue
            await self._open_position(cand.symbol, cand.shares, cand.price)
            self.potential_trading_list.discard(cand.symbol)

    async def _score_candidate(
        self, symbol: str, rank: dict[str, int], n: int
    ) -> Optional[Candidate]:
        """Price/size/trend filter a symbol and, if it clears the quality gate,
        return a scored Candidate. Returns None to skip (and drops from the
        potential list only on hard disqualifiers like price/size)."""
        price = await self._get_price(symbol)
        if price is None:
            return None
        if price < MIN_PRICE:
            self.potential_trading_list.discard(symbol)
            return None

        shares = int(TARGET_NOTIONAL // price)
        if shares < MIN_SHARES:
            self.potential_trading_list.discard(symbol)
            return None

        trend = await self._trend_metrics(symbol)
        if trend is None or not trend.passes:
            return None  # leave on list — trend may form on a later poll

        # Quality gate: must be meaningfully above VWAP with positive momentum.
        if trend.vwap_dist < MIN_VWAP_DISTANCE or trend.momentum < MIN_MOMENTUM:
            return None

        # Composite score in [0, 1].
        activity = 1.0 - rank.get(symbol, n) / n
        trend_score = min(trend.vwap_dist / TREND_SCALE, 1.0)
        score = ACTIVITY_WEIGHT * activity + TREND_WEIGHT * trend_score
        if score < MIN_SCORE:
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
        # Marketable limit caps entry slippage; if it can't cross at +0.5% we skip.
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

    async def monitor_positions(self) -> None:
        self._reset_daily_pnl_if_needed()
        portfolio_by_symbol = await self._positions()

        for symbol, pos in list(self.active_positions.items()):
            port = portfolio_by_symbol.get(symbol)

            if port is None or (port.get("position") or 0) == 0:
                # Ignore a "missing" position right after entry: it's almost
                # always the portfolio feed lagging the fill, not a real exit.
                if now_ny() - pos.entry_time < timedelta(seconds=MONITOR_GRACE_SECONDS):
                    continue
                await self._handle_exit(symbol, pos)
                continue

            market_price = float(port.get("marketPrice") or 0.0)
            if market_price > 0:
                pos.last_market_price = market_price

            if pos.trailing_placed:
                continue
            if market_price <= 0:
                continue

            # P&L from our recorded entry, not IBKR's blended avg cost.
            unrealized = (market_price - pos.entry_price) * pos.shares
            entry_notional = pos.entry_price * pos.shares
            if entry_notional <= 0:
                continue
            pnl_pct = unrealized / entry_notional
            if pnl_pct < PROFIT_TRIGGER_PCT:
                continue

            await self._graduate_to_trailing(pos, unrealized, pnl_pct)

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
        self.potential_trading_list.discard(symbol)
        self.active_positions.pop(symbol, None)

    async def _graduate_to_trailing(
        self, pos: ActivePosition, unrealized: float, pnl_pct: float
    ) -> None:
        # Cancel hard stop, then place trailing. Brief unprotected window is the
        # simplest safe transition (two live SELL stops would over-sell).
        await self._cancel(pos.hard_stop_id)
        pos.hard_stop_id = None

        pos.trailing_id = await self._place_trailing(pos.symbol, pos.shares, TRAILING_PCT)
        pos.trailing_placed = True
        log(f"[{pos.symbol}] +{unrealized:.2f} ({pnl_pct*100:.2f}%) -> trailing {TRAILING_PCT}% placed")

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
            f"algo running via {BACKEND_URL} | max_pos={MAX_CONCURRENT_POSITIONS} "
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
