"""Hedge suggestions for one stock position (the dashboard's Protect card).

Three ways to protect a bare position, each with its numbers worked out:

- a protective stop 2 x ATR(14) away (caps the loss at the stop, gaps aside);
- a market (beta) hedge: the opposite position in an index ETF sized by the
  stock's 1-year beta to it. It removes the market's share of the risk
  (correlation squared of the variance), not the stock's own: the loss is
  not capped;
- options (protective put / collar) are priced by the options previews.

The hedge ETFs are VOO (S&P 500) and IYW (US technology, 0.98 correlated with
QQQ over 2026), not SPY / QQQ: the algos trade SPY, QQQ and QQQM, and IB nets
one account's shares, so a manual SPY short would offset an algo's SPY fills
and shrink its ownership ledger. No algo trades VOO or IYW
(tests/algo_shared/test_paper_symbols.py).
"""

import asyncio
import itertools
import math
import time

from app.core.errors import BadRequestError
from app.core.orders import hedge_math
from app.core.orders.price_ticks import round_to_tick
from app.services.market.market_service import market_service

HEDGE_ETFS = ("VOO", "IYW")
STOP_ATR_MULT = 2.0
ATR_DAYS = 14
HISTORY = "1 Y"
CACHE_SECONDS = 600.0


class HedgeService:
    def __init__(self) -> None:
        self._bars: dict[str, tuple[float, list[dict]]] = {}

    async def _daily(self, symbol: str) -> list[dict]:
        """1 Y of daily RTH bars, cached 10 min (a failed read isn't)."""
        cached = self._bars.get(symbol)
        if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
        bars = await market_service.get_history(symbol, "1 day", HISTORY, True)
        if bars:
            self._bars[symbol] = (time.monotonic(), bars)
        return bars

    async def suggest(self, symbol: str, quantity: float, price: float | None = None) -> dict:
        """Stop and beta-hedge numbers for ``quantity`` shares (signed: + long,
        - short) of ``symbol`` at ``price`` (default: the last daily close)."""
        if not quantity:
            raise BadRequestError("quantity must be non-zero (+ long, - short)")
        etfs = [e for e in HEDGE_ETFS if e != symbol]
        stock, *etf_bars = await asyncio.gather(
            self._daily(symbol), *(self._daily(e) for e in etfs), return_exceptions=True
        )
        if isinstance(stock, BaseException):
            raise stock
        if not stock:
            raise BadRequestError(f"No daily history for {symbol}")
        px = price or float(stock[-1]["close"])
        long = quantity > 0
        value = quantity * px
        size = abs(quantity)

        out: dict = {
            "symbol": symbol,
            "quantity": quantity,
            "price": px,
            "value": value,
            "days": len(stock),
        }
        stock_r = [
            math.log(float(b["close"]) / float(a["close"]))
            for a, b in itertools.pairwise(stock)
            if a["close"] and b["close"]
        ]
        vol = hedge_math.annual_vol(stock_r[-hedge_math.TRADING_DAYS :])
        out["vol"] = vol
        out["var95"] = hedge_math.var95(value, vol) if vol else None

        a = hedge_math.atr(stock, ATR_DAYS)
        if a:
            distance = STOP_ATR_MULT * a
            level = round_to_tick(px - distance if long else px + distance)
            out["stop"] = {
                "method": f"{STOP_ATR_MULT:g} x ATR({ATR_DAYS})",
                "multiple": STOP_ATR_MULT,
                "atr": a,
                "price": level,
                "distance_pct": abs(px - level) / px,
                "max_loss": abs(px - level) * size + hedge_math.commission(size),
                "action": "SELL" if long else "BUY",
                "quantity": size,
            }
        else:
            out["stop"] = None

        hedges = []
        for etf, bars in zip(etfs, etf_bars, strict=True):
            if isinstance(bars, BaseException) or not bars:
                hedges.append({"etf": etf, "error": str(bars) if bars else "no daily history"})
                continue
            ry, rx = hedge_math.aligned_returns(stock, bars)
            fit = hedge_math.beta_corr(
                ry[-hedge_math.TRADING_DAYS :], rx[-hedge_math.TRADING_DAYS :]
            )
            if fit is None:
                hedges.append({"etf": etf, "error": "too little common history for a beta"})
                continue
            beta, corr = fit
            etf_px = float(bars[-1]["close"])
            shares = hedge_math.beta_hedge(quantity, px, beta, etf_px)
            # The hedged book's own daily P&L series, rounding included.
            ry, rx = ry[-hedge_math.TRADING_DAYS :], rx[-hedge_math.TRADING_DAYS :]
            book = [value * y + shares * etf_px * x for y, x in zip(ry, rx, strict=True)]
            mean = sum(book) / len(book)
            book_vol = math.sqrt(sum((b - mean) ** 2 for b in book) / (len(book) - 1))
            hedged_var95 = hedge_math.Z_95 * book_vol
            hedges.append(
                {
                    "etf": etf,
                    "beta": beta,
                    "corr": corr,
                    "etf_price": etf_px,
                    "shares": shares,
                    "action": "SELL" if shares < 0 else "BUY",
                    "notional": abs(shares) * etf_px,
                    "variance_cut": corr * corr,
                    "var95_hedged": hedged_var95,
                    # Open and later close the hedge leg (commissions only;
                    # the spread is about a cent on these ETFs).
                    "cost": 2 * hedge_math.commission(shares) if shares else 0.0,
                    "observations": len(ry),
                }
            )
        usable = [h for h in hedges if h.get("shares")]
        out["hedges"] = hedges
        out["best_hedge"] = max(usable, key=lambda h: h["corr"])["etf"] if usable else None
        return out


hedge_service = HedgeService()
