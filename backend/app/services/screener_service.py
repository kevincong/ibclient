import asyncio
from typing import Optional
from ib_async import Stock
from app.core.ib_connection import ib_connection

# (duration, bar_size) for each interval key
INTERVAL_MAP = {
    "1m":  ("5 D",   "1 min"),
    "5m":  ("10 D",  "5 mins"),
    "15m": ("20 D",  "15 mins"),
    "1h":  ("60 D",  "1 hour"),
    "4h":  ("200 D", "4 hours"),
    "1d":  ("300 D", "1 day"),
    "1W":  ("10 Y",  "1 week"),
}

# Limit concurrent IBKR historical-data requests (pacing rule: ~6/s, 60/10m)
_IB_SEMAPHORE: Optional[asyncio.Semaphore] = None


def _get_semaphore() -> asyncio.Semaphore:
    global _IB_SEMAPHORE
    if _IB_SEMAPHORE is None:
        _IB_SEMAPHORE = asyncio.Semaphore(3)
    return _IB_SEMAPHORE


# ---------------------------------------------------------------------------
# Pure indicator math (no external libraries)
# ---------------------------------------------------------------------------

def _ema(prices: list[float], period: int) -> list[Optional[float]]:
    """Exponential moving average; returns a list aligned with prices."""
    result: list[Optional[float]] = [None] * len(prices)
    if len(prices) < period:
        return result
    k = 2.0 / (period + 1)
    sma = sum(prices[:period]) / period
    result[period - 1] = sma
    for i in range(period, len(prices)):
        result[i] = prices[i] * k + result[i - 1] * (1 - k)
    return result


def _rsi(prices: list[float], period: int = 14) -> Optional[float]:
    """Wilder-smoothed RSI."""
    if len(prices) < period + 1:
        return None
    changes = [prices[i] - prices[i - 1] for i in range(1, len(prices))]
    gains = [c if c > 0 else 0.0 for c in changes]
    losses = [-c if c < 0 else 0.0 for c in changes]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - 100.0 / (1 + rs), 2)


def _macd_values(
    prices: list[float], fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[Optional[float], Optional[float]]:
    """Return (macd_line, signal_line) for the last bar."""
    ema_fast = _ema(prices, fast)
    ema_slow = _ema(prices, slow)

    macd_line_vals: list[float] = []
    for f, s in zip(ema_fast, ema_slow):
        if f is not None and s is not None:
            macd_line_vals.append(f - s)

    if len(macd_line_vals) < signal:
        return None, None

    signal_vals = _ema(macd_line_vals, signal)
    last_macd = macd_line_vals[-1]
    last_signal = signal_vals[-1]
    return (
        round(last_macd, 6) if last_macd is not None else None,
        round(last_signal, 6) if last_signal is not None else None,
    )


def _derive_recommendation(ind: dict) -> tuple[str, int, int, int]:
    """
    Count bull/bear/neutral signals and produce a recommendation string.
    Signals checked:
      RSI oversold/overbought, MACD cross, price vs EMA20/50/200, EMA20 vs EMA50
    """
    bull = bear = neutral = 0

    rsi = ind.get("RSI")
    if rsi is not None:
        if rsi < 30:
            bull += 1
        elif rsi > 70:
            bear += 1
        else:
            neutral += 1

    if ind.get("macd_bullish"):
        bull += 1
    elif ind.get("macd_bearish"):
        bear += 1
    else:
        neutral += 1

    for flag_bull, flag_bear in [
        ("above_ema20", "below_ema20"),
        ("above_ema50", "below_ema50"),
        ("above_ema200", "below_ema200"),
        ("ema20_above_ema50", "ema20_below_ema50"),
    ]:
        if ind.get(flag_bull):
            bull += 1
        elif ind.get(flag_bear):
            bear += 1
        else:
            neutral += 1

    total = bull + bear + neutral
    if total == 0:
        rec = "NEUTRAL"
    elif bull >= total * 0.7:
        rec = "STRONG_BUY"
    elif bull > bear:
        rec = "BUY"
    elif bear >= total * 0.7:
        rec = "STRONG_SELL"
    elif bear > bull:
        rec = "SELL"
    else:
        rec = "NEUTRAL"

    return rec, bull, bear, neutral


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------

PRESETS = [
    {
        "id": "rsi_oversold",
        "name": "RSI Oversold",
        "description": "RSI below 30 — potentially oversold",
        "criteria": [{"indicator": "RSI", "operator": "<", "value": 30}],
    },
    {
        "id": "rsi_overbought",
        "name": "RSI Overbought",
        "description": "RSI above 70 — potentially overbought",
        "criteria": [{"indicator": "RSI", "operator": ">", "value": 70}],
    },
    {
        "id": "macd_bullish",
        "name": "MACD Bullish",
        "description": "MACD line above signal line",
        "criteria": [{"indicator": "macd_bullish", "operator": "==", "value": True}],
    },
    {
        "id": "macd_bearish",
        "name": "MACD Bearish",
        "description": "MACD line below signal line",
        "criteria": [{"indicator": "macd_bearish", "operator": "==", "value": True}],
    },
    {
        "id": "above_ema200",
        "name": "Above EMA200",
        "description": "Price above 200-period EMA (bullish trend)",
        "criteria": [{"indicator": "above_ema200", "operator": "==", "value": True}],
    },
    {
        "id": "below_ema200",
        "name": "Below EMA200",
        "description": "Price below 200-period EMA (bearish trend)",
        "criteria": [{"indicator": "below_ema200", "operator": "==", "value": True}],
    },
    {
        "id": "strong_buy",
        "name": "Strong Buy",
        "description": "All computed signals lean bullish (≥70% buy signals)",
        "criteria": [{"indicator": "recommendation", "operator": "==", "value": "STRONG_BUY"}],
    },
    {
        "id": "strong_sell",
        "name": "Strong Sell",
        "description": "All computed signals lean bearish (≥70% sell signals)",
        "criteria": [{"indicator": "recommendation", "operator": "==", "value": "STRONG_SELL"}],
    },
    {
        "id": "golden_cross",
        "name": "Golden Cross",
        "description": "EMA20 above EMA50 (bullish momentum)",
        "criteria": [{"indicator": "ema20_above_ema50", "operator": "==", "value": True}],
    },
    {
        "id": "death_cross",
        "name": "Death Cross",
        "description": "EMA20 below EMA50 (bearish momentum)",
        "criteria": [{"indicator": "ema20_below_ema50", "operator": "==", "value": True}],
    },
]


# ---------------------------------------------------------------------------
# Criteria matching
# ---------------------------------------------------------------------------

def _check_criteria(analysis: dict, criteria: list) -> bool:
    ind = analysis["indicators"]
    rec = analysis["recommendation"]
    for c in criteria:
        indicator = c["indicator"]
        op = c["operator"]
        value = c["value"]

        if indicator == "recommendation":
            actual = rec
            if op == "==" and actual != value:
                return False
            elif op == "in" and actual not in value:
                return False
        else:
            actual = ind.get(indicator)
            if actual is None:
                return False
            if op == "<" and not (actual < value):
                return False
            elif op == "<=" and not (actual <= value):
                return False
            elif op == ">" and not (actual > value):
                return False
            elif op == ">=" and not (actual >= value):
                return False
            elif op == "==" and actual != value:
                return False
    return True


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class ScreenerService:

    async def get_indicators(self, symbol: str, interval: str = "1d") -> dict:
        """
        Fetch real-time IBKR bars and compute RSI, MACD, EMA20/50/200.
        Data is current-bar accurate (no delay beyond normal market data).
        """
        duration, bar_size = INTERVAL_MAP.get(interval, ("300 D", "1 day"))
        ib = ib_connection.get_ib()

        contract = Stock(symbol, "SMART", "USD")
        await ib.qualifyContractsAsync(contract)

        async with _get_semaphore():
            bars = await ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",
                durationStr=duration,
                barSizeSetting=bar_size,
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
                keepUpToDate=False,
            )

        if not bars:
            raise RuntimeError(f"No bar data returned for {symbol}")

        closes = [b.close for b in bars]
        current_close = closes[-1]

        rsi = _rsi(closes)
        macd, macd_sig = _macd_values(closes)
        ema20_vals = _ema(closes, 20)
        ema50_vals = _ema(closes, 50)
        ema200_vals = _ema(closes, 200)
        ema20 = ema20_vals[-1]
        ema50 = ema50_vals[-1]
        ema200 = ema200_vals[-1]

        def _bool(a, b, op):
            if a is None or b is None:
                return None
            return a > b if op == ">" else a < b

        ind = {
            "RSI": rsi,
            "MACD": macd,
            "MACD_signal": macd_sig,
            "EMA20": round(ema20, 4) if ema20 else None,
            "EMA50": round(ema50, 4) if ema50 else None,
            "EMA200": round(ema200, 4) if ema200 else None,
            "close": current_close,
            "volume": bars[-1].volume,
            # derived booleans
            "macd_bullish": _bool(macd, macd_sig, ">"),
            "macd_bearish": _bool(macd, macd_sig, "<"),
            "above_ema20": _bool(current_close, ema20, ">"),
            "below_ema20": _bool(current_close, ema20, "<"),
            "above_ema50": _bool(current_close, ema50, ">"),
            "below_ema50": _bool(current_close, ema50, "<"),
            "above_ema200": _bool(current_close, ema200, ">"),
            "below_ema200": _bool(current_close, ema200, "<"),
            "ema20_above_ema50": _bool(ema20, ema50, ">"),
            "ema20_below_ema50": _bool(ema20, ema50, "<"),
        }

        rec, bull, bear, neutral = _derive_recommendation(ind)

        return {
            "symbol": symbol,
            "exchange": contract.primaryExch or contract.exchange,
            "interval": interval,
            "bars_used": len(closes),
            "recommendation": rec,
            "summary": {"buy": bull, "sell": bear, "neutral": neutral},
            "indicators": ind,
        }

    async def _safe_fetch(self, symbol: str, interval: str) -> dict:
        try:
            return await self.get_indicators(symbol, interval)
        except Exception as e:
            return {"symbol": symbol, "error": str(e)}

    async def scan(self, symbols: list, criteria: list, interval: str = "1d") -> dict:
        """
        Fetch indicators for all symbols concurrently, filter by criteria.
        Criteria are ANDed (all must pass).
        """
        tasks = [self._safe_fetch(s, interval) for s in symbols]
        results = await asyncio.gather(*tasks)

        matches, errors = [], []
        for r in results:
            if "error" in r:
                errors.append({"symbol": r["symbol"], "error": r["error"]})
            elif not criteria or _check_criteria(r, criteria):
                matches.append(r)

        return {
            "scanned": len(symbols),
            "matched": len(matches),
            "matches": matches,
            "errors": errors,
        }

    def get_presets(self) -> list:
        return PRESETS


screener_service = ScreenerService()
