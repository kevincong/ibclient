"""RSI(2) pullback algo: buy short, sharp dips in index ETFs that are in an
uptrend, sell into the first bounce.

Larry Connors' short-term mean reversion rule (Connors & Alvarez, "Short Term
Trading Strategies That Work", 2008): when a broad ETF trading above its
200-day average closes with a 2-day RSI under 10 (RSI_ENTRY), buy near the
close; sell
once it closes back above its 5-day average. The edge is the well-documented
short-horizon reversal of index ETFs after sharp selloffs (it lives mostly in
the next session and overnight), filtered to uptrends.

Once a day, inside a late-session window (default 15:50-15:57, shifted on
early closes), using daily bars whose last bar is today's session so far:
  * exit: a held symbol whose price is above its 5-day average, or that has
    been held RSI_MAX_HOLD_DAYS sessions, is sold
  * entry: a symbol not held, price above its 200-day average, RSI(2) below
    RSI_ENTRY is bought for RSI_NOTIONAL dollars

No stop by design: the entries are already down-moves and the rule's
published tests lose with stops; the trend filter, the time exit and the
small, diversified size are the risk control. Holds overnight, a few days at
most. Evidence (backend/algo/README.md): profitable on one bull year of data,
lost on the Oct-Nov 2026 holdout, weak on symbols outside its universe —
paper only until a longer history confirms it.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP.

Run (backend must be up):
    python backend/algo/rsi_pullback_algo.py
"""

import asyncio
import os
from datetime import date, time

from utils import (
    BACKEND_URL,
    BackendClient,
    close_shifted,
    is_rth,
    make_logger,
    now_ny,
    order_flags,
    run_algo,
    session,
)

SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get("RSI_SYMBOLS", "SPY,QQQ,IWM,XLK,EFA,EWA,EWC").split(",")
    if s.strip()
]

CYCLE_SECONDS = 30
DECIDE_START = time(15, 50)  # daily bars are nearly final; leaves time to fill
DECIDE_END = time(15, 57)

RSI_PERIOD = 2
ENTRY_RSI = float(os.environ.get("RSI_ENTRY", "10"))
TREND_DAYS = 200  # only buy dips above the 200-day average
EXIT_MA_DAYS = 5  # sell once the price is back above the 5-day average
MAX_HOLD_DAYS = int(os.environ.get("RSI_MAX_HOLD_DAYS", "10"))  # sessions
LOOKBACK_DURATION = "1 Y"

NOTIONAL = float(os.environ.get("RSI_NOTIONAL", "2000"))
MAX_POSITIONS = int(os.environ.get("RSI_MAX_POSITIONS", "10"))  # held at once, at most
QUOTE_BUFFER_PCT = 0.0005  # cross the touch by 0.05%
MAX_SPREAD_PCT = 0.0015  # these books are penny-wide; wider means bad data

# Dated lines: it decides about the same minute each day, so a time-only stamp wouldn't wrap
# between days and scripts/pnl_check.py would read one day's lines as the next's (12-09 -> 12-10).
log = make_logger("rsi_pullback", time_fmt="%m-%d %H:%M:%S")


def rsi(closes: list[float], period: int = RSI_PERIOD) -> float | None:
    """Wilder's RSI of the last close."""
    if len(closes) <= period:
        return None
    gain = loss = 0.0
    for i in range(1, len(closes)):
        change = closes[i] - closes[i - 1]
        up, down = max(change, 0.0), max(-change, 0.0)
        if i <= period:
            gain += up / period
            loss += down / period
        else:
            gain = (gain * (period - 1) + up) / period
            loss = (loss * (period - 1) + down) / period
    if loss == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + gain / loss)


def ibs(bar: dict | None) -> float | None:
    """Internal bar strength of a daily bar: where the close sits in the day's
    range (0 = at the low, 1 = at the high); None for a flat or missing bar.
    Logged at each entry to judge the 'close near the low' idea (#81) on a
    fresh sample; it doesn't gate anything."""
    try:
        high, low, close = float(bar["high"]), float(bar["low"]), float(bar["close"])
    except KeyError, TypeError, ValueError:
        return None
    return (close - low) / (high - low) if high > low else None


def signal(closes: list[float]) -> dict | None:
    """RSI, trend and exit-average read-outs for daily closes whose last
    value is today's price; None without enough history."""
    if len(closes) < TREND_DAYS:
        return None
    price = closes[-1]
    return {
        "price": price,
        "rsi": rsi(closes),
        "uptrend": price > sum(closes[-TREND_DAYS:]) / TREND_DAYS,
        "above_exit_ma": price > sum(closes[-EXIT_MA_DAYS:]) / EXIT_MA_DAYS,
    }


def to_buy(reads: dict[str, dict], held: set[str], sold: set[str], places: int) -> list[str]:
    """The day's purchases: every symbol in an uptrend with RSI(2) under ENTRY_RSI that isn't held
    and wasn't sold today, the lowest RSI first (then by name), as many as there are free places.
    On a day when nearly everything signals the limit decides, not the order of the list."""
    want = sorted(
        (read["rsi"], symbol)
        for symbol, read in reads.items()
        if symbol not in held | sold and read["uptrend"] and read["rsi"] < ENTRY_RSI
    )
    return [symbol for _, symbol in want[: max(0, places - len(held))]]


def decide_window_label(now=None) -> str:
    """The decide window as it applies today (shifted on an early-close day), for the banner."""
    now = now or now_ny()
    start, end = close_shifted(DECIDE_START, now), close_shifted(DECIDE_END, now)
    return f"{start:%H:%M}-{end:%H:%M}"


class RsiPullbackAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="rsi_pullback")
        self.held: dict[str, int] = {}  # symbol -> sessions held (0 on the entry day)
        self._decided_day: date | None = None
        self._sold: tuple[date | None, set[str]] = (None, set())  # today's sales: not bought again
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    async def _bars(self, symbol: str) -> list[dict]:
        bars = await self.backend.history(symbol, "1 day", LOOKBACK_DURATION, use_rth=True)
        return [b for b in bars or [] if b.get("close") and b["close"] > 0]

    async def _limit_price(
        self, symbol: str, action: str, any_spread: bool = False
    ) -> float | None:
        quote = await self.backend.quote(symbol)
        if not quote:
            return None
        spread = quote.get("spread_pct")
        if not any_spread and spread is not None and spread > MAX_SPREAD_PCT:
            log(f"[{symbol}] skipped: spread {spread * 100:.2f}% > {MAX_SPREAD_PCT * 100:.2f}%")
            return None
        ref = quote.get("ask") if action == "BUY" else quote.get("bid")
        if not ref:
            return None
        sign = 1 if action == "BUY" else -1
        return round(ref * (1 + sign * QUOTE_BUFFER_PCT), 2)

    async def _sell(self, symbol: str, why: str, any_spread: bool = False) -> bool:
        # Own shares only: another algo or a manual order may hold the symbol too.
        positions = await self.backend.owned_positions()
        if positions is None:
            return False  # unknown isn't flat: retried next cycle
        shares = int((positions.get(symbol) or {}).get("position") or 0)
        if shares <= 0:
            self.held.pop(symbol, None)
            return True
        price = await self._limit_price(symbol, "SELL", any_spread)
        if price is None:
            return False
        flags = order_flags(session(now_ny()))
        result = await self.backend.fill_limit(symbol, "SELL", shares, price, **flags)
        filled = int(result.get("filled") or 0) if result else 0
        if filled < shares:
            log(f"[{symbol}] exit partial/unfilled {filled}/{shares}; retrying next cycle")
            return False
        log(f"[{symbol}] SOLD {shares} @ ~{price:.2f} ({why})")
        self.held.pop(symbol, None)
        return True

    async def _buy(self, symbol: str, read: dict) -> bool:
        price = await self._limit_price(symbol, "BUY")
        if price is None:
            return False
        shares = int(NOTIONAL // price)
        if shares < 1:
            log(f"[{symbol}] ${NOTIONAL:.0f} buys < 1 share @ {price:.2f}")
            return True  # nothing to retry today
        result = await self.backend.fill_limit(symbol, "BUY", shares, price)
        filled = int(result.get("filled") or 0) if result else 0
        if filled <= 0:
            log(f"[{symbol}] entry did not fill; retrying next cycle")
            return False
        ibs_note = f", IBS {read['ibs']:.2f}" if read.get("ibs") is not None else ""
        log(
            f"[{symbol}] BOUGHT {filled} @ ~{price:.2f} "
            f"(RSI2 {read['rsi']:.1f}, above 200-day{ibs_note})"
        )
        self.held[symbol] = 0
        return True

    def _in_window(self) -> bool:
        now = now_ny()
        start, end = close_shifted(DECIDE_START, now), close_shifted(DECIDE_END, now)
        return now.weekday() < 5 and start <= now.time() < end

    async def _cycle(self) -> None:
        now = now_ny()
        if not is_rth(now) or not self._in_window() or self._decided_day == now.date():
            return
        if not await self.backend.market_data_live():
            return  # decide on live prices only; the window is retried next cycle
        if self._sold[0] != now.date():
            self._sold = (now.date(), set())
        sold = self._sold[1]
        done, reads = True, {}
        for symbol in SYMBOLS:
            bars = await self._bars(symbol)
            read = signal([b["close"] for b in bars])
            if read is not None:
                read["ibs"] = ibs(bars[-1])
            if read is None or read["rsi"] is None:
                log(f"[{symbol}] not enough daily history for the signal")
                continue
            reads[symbol] = read
        for symbol in [s for s in reads if s in self.held]:  # sales first: they free places
            if reads[symbol]["above_exit_ma"]:
                why = "back above the 5-day average"
            elif self.held[symbol] >= MAX_HOLD_DAYS:
                why = f"held {MAX_HOLD_DAYS} sessions"
            else:
                continue
            if await self._sell(symbol, why):
                sold.add(symbol)
            else:
                done = False
        for symbol in to_buy(reads, set(self.held), sold, MAX_POSITIONS):
            done &= await self._buy(symbol, reads[symbol])
        if done:
            self._decided_day = now.date()
            for symbol in self.held:
                self.held[symbol] += 1  # one more session held at tomorrow's decision

    async def _reconcile(self) -> None:
        """Adopt this algo's own positions (ledger) after a restart; their
        holding period restarts from today."""
        owned = await self.backend.owned_positions_answered()
        for symbol, pos in owned.items():
            if symbol in SYMBOLS and (pos.get("position") or 0) > 0:
                self.held[symbol] = 0
                log(f"adopted existing holding: {symbol} x{int(pos['position'])}")

    async def flatten_owned(self) -> None:
        """Asked for by hand: at any hour and at any spread."""
        for symbol in list(self.held):
            await self._sell(symbol, "flatten", any_spread=True)

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | symbols={','.join(SYMBOLS)} "
            f"RSI{RSI_PERIOD}<{ENTRY_RSI:g} above {TREND_DAYS}-day, exit above "
            f"{EXIT_MA_DAYS}-day or {MAX_HOLD_DAYS} sessions | ${NOTIONAL:.0f} each, "
            f"at most {MAX_POSITIONS} at once | "
            f"decide {decide_window_label()} ET"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    run_algo(RsiPullbackAlgo(), log)


if __name__ == "__main__":
    main()
