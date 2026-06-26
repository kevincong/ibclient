"""Top Trade Rate algo.

Polls IBKR's TOP_TRADE_RATE scanner, applies entry filters, opens guarded
long positions, and graduates them to a trailing stop once they've earned
a profit cushion. Designed to run standalone alongside the FastAPI backend
on a distinct IBKR clientId.

Run:
    python backend/algo/top_trade_rate_algo.py
"""

import asyncio
import json
import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from ib_async import (
    IB,
    Contract,
    LimitOrder,
    Order,
    ScannerSubscription,
    Stock,
    StopOrder,
    Trade,
)


CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "config.json")

# Distinct clientId so this coexists with the FastAPI server (1/2) and MCP.
ALGO_CLIENT_ID = 7

# Cadence
POLL_INTERVAL_SECONDS = 60       # scanner refresh
MONITOR_INTERVAL_SECONDS = 5     # P&L / exit monitor

# Entry filters
MIN_PRICE = 5.0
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
TREND_SCALE = 0.01              # +1% above VWAP saturates the trend sub-score
MIN_VWAP_DISTANCE = 0.003       # must sit >=0.3% above VWAP to qualify
MIN_MOMENTUM = 0.0             # window return must be positive
MIN_SCORE = 0.5                # composite quality threshold to enter

# Risk
HARD_STOP_PCT = 0.015            # initial stop at -1.5%
PROFIT_TRIGGER_PCT = 0.015       # graduate to trailing at +1.5% unrealized
TRAILING_PCT = 3.0               # 3% trailing stop
MAX_CONCURRENT_POSITIONS = 3
DAILY_LOSS_LIMIT = -30.0         # halt new entries once realized P&L is below this
COOLDOWN_MINUTES = 30
NO_ENTRY_BEFORE_CLOSE_MINUTES = 15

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
    contract: Contract  # order-ready (SMART-routed) contract for child orders
    hard_stop_trade: Optional[Trade] = None
    trailing_trade: Optional[Trade] = None
    trailing_placed: bool = False


@dataclass
class TrendMetrics:
    passes: bool        # basic uptrend: last close > VWAP and > previous high
    vwap_dist: float    # fractional distance of last close above VWAP
    momentum: float     # fractional return over the lookback window


@dataclass
class Candidate:
    symbol: str
    contract: Contract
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
        self.ib = IB()
        self.config = self._load_config()
        self.potential_trading_list: set[str] = set()
        self.active_positions: dict[str, ActivePosition] = {}
        self.cooldowns: dict[str, datetime] = {}
        self.daily_pnl: float = 0.0
        self._pnl_date = None
        self._running = False

    @staticmethod
    def _load_config() -> dict:
        with open(CONFIG_PATH, "r") as f:
            return json.load(f)

    async def connect(self) -> None:
        mode = self.config.get("default_mode", "paper_trading")
        cfg = self.config[mode]
        await self.ib.connectAsync(
            host=cfg["host"],
            port=cfg["port"],
            clientId=ALGO_CLIENT_ID,
            timeout=10,
        )
        log(f"connected mode={mode} clientId={ALGO_CLIENT_ID}")

    async def disconnect(self) -> None:
        if self.ib.isConnected():
            self.ib.disconnect()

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

    # --- IBKR helpers ---

    async def fetch_top_trade_rate(self, limit: int = 20) -> list[str]:
        sub = ScannerSubscription(
            instrument="STK",
            locationCode="STK.US",
            scanCode="TOP_TRADE_RATE",
            numberOfRows=limit,
        )
        rows = await self.ib.reqScannerDataAsync(sub)
        return list(dict.fromkeys(r.contractDetails.contract.symbol for r in rows))

    async def _qualify(self, symbol: str):
        contract = Stock(symbol, "SMART", "USD")
        await self.ib.qualifyContractsAsync(contract)
        return contract

    async def _get_price(self, contract) -> Optional[float]:
        ticker = self.ib.reqMktData(contract, "", False, False)
        try:
            await asyncio.sleep(1.2)
            price = ticker.marketPrice()
            if price is None or price <= 0 or price != price:  # NaN guard
                price = ticker.last or ticker.close
            return float(price) if price and price > 0 else None
        finally:
            self.ib.cancelMktData(contract)

    async def _trend_metrics(self, contract) -> Optional[TrendMetrics]:
        bars = await self.ib.reqHistoricalDataAsync(
            contract,
            endDateTime="",
            durationStr=TREND_DURATION,
            barSizeSetting=TREND_BAR_SIZE,
            whatToShow="TRADES",
            useRTH=True,
            formatDate=1,
        )
        if not bars or len(bars) < 3:
            return None
        total_vol = sum(b.volume for b in bars if b.volume)
        if total_vol <= 0:
            return None
        vwap = (
            sum(((b.high + b.low + b.close) / 3.0) * b.volume for b in bars if b.volume)
            / total_vol
        )
        last, prev, first = bars[-1], bars[-2], bars[0]
        vwap_dist = (last.close - vwap) / vwap if vwap else 0.0
        momentum = (last.close - first.close) / first.close if first.close else 0.0
        passes = last.close > vwap and last.close > prev.high
        return TrendMetrics(passes=passes, vwap_dist=vwap_dist, momentum=momentum)

    @staticmethod
    def _avg_fill(trade: Optional[Trade]) -> Optional[float]:
        if not trade:
            return None
        price = getattr(trade.orderStatus, "avgFillPrice", None)
        return float(price) if price else None

    def _held_symbols(self) -> set[str]:
        """Symbols with a live broker position (any client), to block re-entry."""
        return {p.contract.symbol for p in self.ib.positions() if p.position != 0}

    def _latest_sell_fill_price(self, symbol: str) -> Optional[float]:
        """Most recent closing sell price for a symbol, for manual-exit P&L."""
        sells = [
            f for f in self.ib.fills()
            if f.contract.symbol == symbol and f.execution.side == "SLD"
        ]
        if not sells:
            return None
        latest = max(sells, key=lambda f: f.execution.time)
        price = latest.execution.avgPrice or latest.execution.price
        return float(price) if price else None

    # --- startup reconciliation (#4) ---

    async def _reconcile_existing_positions(self) -> None:
        """Adopt any long positions that already exist at the broker so we don't
        double-buy on restart, and ensure each has a protective stop."""
        await asyncio.sleep(1.0)  # let account/order sync settle after connect
        try:
            await self.ib.reqAllOpenOrdersAsync()
        except Exception:
            pass
        open_trades = self.ib.openTrades()

        for item in self.ib.portfolio():
            if item.position <= 0:  # manage longs only
                continue
            symbol = item.contract.symbol
            shares = int(item.position)
            entry = float(item.averageCost or item.marketPrice or 0.0)

            # Portfolio contracts carry primaryExchange but no exchange; child
            # orders need SMART routing set explicitly.
            contract = item.contract
            contract.exchange = "SMART"

            stop = next(
                (
                    t for t in open_trades
                    if t.contract.symbol == symbol
                    and t.order.action == "SELL"
                    and t.order.orderType in ("STP", "TRAIL")
                ),
                None,
            )
            is_trail = bool(stop and stop.order.orderType == "TRAIL")
            pos = ActivePosition(
                symbol=symbol,
                shares=shares,
                entry_price=entry,
                entry_time=now_ny(),
                contract=contract,
                hard_stop_trade=stop if (stop and not is_trail) else None,
                trailing_trade=stop if is_trail else None,
                trailing_placed=is_trail,
            )

            if stop is None and entry > 0:
                stop_price = round(entry * (1 - HARD_STOP_PCT), 2)
                pos.hard_stop_trade = self.ib.placeOrder(
                    contract, StopOrder("SELL", shares, stop_price)
                )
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
        held = self._held_symbols()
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
            if cand.symbol in self.active_positions or cand.symbol in self._held_symbols():
                self.potential_trading_list.discard(cand.symbol)
                continue
            await self._open_position(cand.contract, cand.symbol, cand.shares, cand.price)
            self.potential_trading_list.discard(cand.symbol)

    async def _score_candidate(
        self, symbol: str, rank: dict[str, int], n: int
    ) -> Optional[Candidate]:
        """Price/size/trend filter a symbol and, if it clears the quality gate,
        return a scored Candidate. Returns None to skip (and drops from the
        potential list only on hard disqualifiers like price/size)."""
        contract = await self._qualify(symbol)
        price = await self._get_price(contract)
        if price is None:
            return None
        if price < MIN_PRICE:
            self.potential_trading_list.discard(symbol)
            return None

        shares = int(TARGET_NOTIONAL // price)
        if shares < MIN_SHARES:
            self.potential_trading_list.discard(symbol)
            return None

        trend = await self._trend_metrics(contract)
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
            contract=contract,
            price=price,
            shares=shares,
            score=score,
            activity=activity,
            trend=trend_score,
        )

    async def _open_position(self, contract, symbol: str, shares: int, ref_price: float) -> None:
        # Marketable limit caps entry slippage; if it can't cross at +0.5% we skip (#6).
        limit_price = round(ref_price * (1 + LIMIT_SLIPPAGE_PCT), 2)
        log(f"[{symbol}] BUY {shares} marketable-limit @ {limit_price:.2f} (ref {ref_price:.2f})")
        buy_trade = self.ib.placeOrder(contract, LimitOrder("BUY", shares, limit_price))

        for _ in range(30):  # wait up to ~15s for a fill
            await asyncio.sleep(0.5)
            if buy_trade.orderStatus.status in ("Filled", "Cancelled", "ApiCancelled"):
                break

        filled = int(buy_trade.orderStatus.filled or 0)
        if filled <= 0:
            log(f"[{symbol}] entry did not fill ({buy_trade.orderStatus.status}); cancelling")
            try:
                self.ib.cancelOrder(buy_trade.order)
            except Exception:
                pass
            return

        if buy_trade.orderStatus.status != "Filled":
            # Partial fill: cancel the remainder and manage what we got.
            try:
                self.ib.cancelOrder(buy_trade.order)
            except Exception:
                pass
            log(f"[{symbol}] partial fill {filled}/{shares}; managing filled shares")

        fill_price = float(buy_trade.orderStatus.avgFillPrice or ref_price)
        stop_price = round(fill_price * (1 - HARD_STOP_PCT), 2)
        stop_trade = self.ib.placeOrder(contract, StopOrder("SELL", filled, stop_price))
        log(f"[{symbol}] filled {filled} @ {fill_price:.2f} | hard stop @ {stop_price:.2f}")

        self.active_positions[symbol] = ActivePosition(
            symbol=symbol,
            shares=filled,
            entry_price=fill_price,
            entry_time=now_ny(),
            contract=contract,
            hard_stop_trade=stop_trade,
        )

    # --- position monitoring ---

    async def monitor_positions(self) -> None:
        self._reset_daily_pnl_if_needed()
        portfolio_by_symbol = {p.contract.symbol: p for p in self.ib.portfolio()}

        for symbol, pos in list(self.active_positions.items()):
            port = portfolio_by_symbol.get(symbol)

            if port is None or port.position == 0:
                self._handle_exit(symbol, pos)
                continue

            if pos.trailing_placed:
                continue

            market_price = float(port.marketPrice or 0.0)
            if market_price <= 0:
                continue

            # P&L from our recorded entry, not IBKR's blended avg cost (#1).
            unrealized = (market_price - pos.entry_price) * pos.shares
            entry_notional = pos.entry_price * pos.shares
            if entry_notional <= 0:
                continue
            pnl_pct = unrealized / entry_notional
            if pnl_pct < PROFIT_TRIGGER_PCT:
                continue

            await self._graduate_to_trailing(pos, unrealized, pnl_pct)

    def _handle_exit(self, symbol: str, pos: ActivePosition) -> None:
        # Robust exit price: our stop fills first, else the latest sell fill (#3).
        exit_price = (
            self._avg_fill(pos.trailing_trade)
            or self._avg_fill(pos.hard_stop_trade)
            or self._latest_sell_fill_price(symbol)
        )
        realized = (exit_price - pos.entry_price) * pos.shares if exit_price else 0.0
        self.daily_pnl += realized
        self.cooldowns[symbol] = now_ny()
        shown = f"{exit_price:.2f}" if exit_price else "?"
        log(f"[{symbol}] exited @ {shown} realized={realized:+.2f} | dailyPnL={self.daily_pnl:+.2f}")

        for t in (pos.hard_stop_trade, pos.trailing_trade):
            if t and not t.isDone():
                try:
                    self.ib.cancelOrder(t.order)
                except Exception:
                    pass
        self.potential_trading_list.discard(symbol)
        self.active_positions.pop(symbol, None)

    async def _graduate_to_trailing(
        self, pos: ActivePosition, unrealized: float, pnl_pct: float
    ) -> None:
        # Cancel hard stop, then place trailing. Brief unprotected window is the
        # simplest safe transition (two live SELL stops would over-sell).
        if pos.hard_stop_trade and not pos.hard_stop_trade.isDone():
            try:
                self.ib.cancelOrder(pos.hard_stop_trade.order)
            except Exception:
                pass
            for _ in range(10):  # brief wait for cancel ack
                if pos.hard_stop_trade.isDone():
                    break
                await asyncio.sleep(0.2)

        trail = Order(
            action="SELL",
            totalQuantity=pos.shares,
            orderType="TRAIL",
            trailingPercent=TRAILING_PCT,
        )
        pos.trailing_trade = self.ib.placeOrder(pos.contract, trail)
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
        await self.connect()
        await self._reconcile_existing_positions()
        self._running = True
        log(
            f"algo running | max_pos={MAX_CONCURRENT_POSITIONS} "
            f"daily_loss_limit={DAILY_LOSS_LIMIT} target_notional={TARGET_NOTIONAL}"
        )
        # Scanning and monitoring run independently so a slow scan never starves
        # position monitoring (#5).
        await asyncio.gather(self._scan_loop(), self._monitor_loop())


def main() -> None:
    algo = TopTradeRateAlgo()

    async def runner():
        try:
            await algo.run()
        finally:
            await algo.disconnect()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        log("stopping (keyboard interrupt)")


if __name__ == "__main__":
    main()
