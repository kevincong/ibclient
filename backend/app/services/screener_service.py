"""
Stock screener service using the tradingview-screener library.

Data freshness
--------------
Without a TradingView session cookie the endpoint returns data with a
~15-minute delay for US exchanges ("delayed_streaming_900").
To get real-time data, set the TV_SESSION_ID environment variable to the
value of your TradingView session cookie (logged-in account, free tier is
enough for most US stocks).  Retrieve it from browser DevTools →
Application → Cookies → tradingview.com → sessionid.
"""

import asyncio
import math
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from tradingview_screener import Column, Query

# ---------------------------------------------------------------------------
# Interval mapping  →  column suffix used by TradingView screener API
# ---------------------------------------------------------------------------
INTERVAL_SUFFIX: dict[str, str] = {
    "1m":  "|1",
    "5m":  "|5",
    "15m": "|15",
    "30m": "|30",
    "1h":  "|60",
    "2h":  "|120",
    "4h":  "|240",
    "1d":  "",       # daily is the default; no suffix needed
    "1W":  "|1W",
    "1M":  "|1M",
}

# Base indicator column roots (suffix appended at query time)
_INDICATOR_ROOTS = [
    "RSI",
    "MACD.macd",
    "MACD.signal",
    "EMA20",
    "EMA50",
    "EMA200",
    "Recommend.All",
    "volume",
    "close",
]

_executor = ThreadPoolExecutor(max_workers=4)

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
        "description": "TradingView overall recommendation: Strong Buy",
        "criteria": [{"indicator": "recommendation", "operator": "==", "value": "STRONG_BUY"}],
    },
    {
        "id": "strong_sell",
        "name": "Strong Sell",
        "description": "TradingView overall recommendation: Strong Sell",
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
# Helpers
# ---------------------------------------------------------------------------

def _clean(v) -> Optional[float]:
    """Convert NaN / None to Python None."""
    if v is None:
        return None
    try:
        if math.isnan(float(v)):
            return None
    except (TypeError, ValueError):
        return None
    return float(v)


def _bool_cmp(a, b, gt: bool) -> Optional[bool]:
    if a is None or b is None:
        return None
    return (a > b) if gt else (a < b)


def _score_to_recommendation(score: Optional[float]) -> str:
    """Map TradingView's Recommend.All float (−1 … +1) to a label."""
    if score is None:
        return "NEUTRAL"
    if score >= 0.5:
        return "STRONG_BUY"
    if score >= 0.1:
        return "BUY"
    if score > -0.1:
        return "NEUTRAL"
    if score > -0.5:
        return "SELL"
    return "STRONG_SELL"


def _build_indicators(row: dict, suffix: str, close_val: Optional[float]) -> dict:
    def g(root: str) -> Optional[float]:
        return _clean(row.get(f"{root}{suffix}"))

    rsi        = g("RSI")
    macd       = g("MACD.macd")
    macd_sig   = g("MACD.signal")
    ema20      = g("EMA20")
    ema50      = g("EMA50")
    ema200     = g("EMA200")

    return {
        "RSI":          rsi,
        "MACD":         macd,
        "MACD_signal":  macd_sig,
        "EMA20":        ema20,
        "EMA50":        ema50,
        "EMA200":       ema200,
        "close":        close_val,
        "volume":       _clean(row.get(f"volume{suffix}")),
        # derived booleans
        "macd_bullish":      _bool_cmp(macd, macd_sig, gt=True),
        "macd_bearish":      _bool_cmp(macd, macd_sig, gt=False),
        "above_ema20":       _bool_cmp(close_val, ema20,  gt=True),
        "below_ema20":       _bool_cmp(close_val, ema20,  gt=False),
        "above_ema50":       _bool_cmp(close_val, ema50,  gt=True),
        "below_ema50":       _bool_cmp(close_val, ema50,  gt=False),
        "above_ema200":      _bool_cmp(close_val, ema200, gt=True),
        "below_ema200":      _bool_cmp(close_val, ema200, gt=False),
        "ema20_above_ema50": _bool_cmp(ema20, ema50, gt=True),
        "ema20_below_ema50": _bool_cmp(ema20, ema50, gt=False),
    }


def _count_signals(ind: dict, rsi: Optional[float]) -> tuple[int, int, int]:
    bull_keys   = ["macd_bullish", "above_ema20", "above_ema50", "above_ema200", "ema20_above_ema50"]
    bear_keys   = ["macd_bearish", "below_ema20",  "below_ema50",  "below_ema200",  "ema20_below_ema50"]
    bull = sum(1 for k in bull_keys if ind.get(k))
    bear = sum(1 for k in bear_keys if ind.get(k))
    neutral = 5 - bull - bear
    if rsi is not None:
        if rsi < 30:   bull += 1
        elif rsi > 70: bear += 1
        else:          neutral += 1
    return bull, bear, neutral


def _check_criteria(analysis: dict, criteria: list) -> bool:
    ind = analysis["indicators"]
    rec = analysis["recommendation"]
    for c in criteria:
        key = c["indicator"]
        op  = c["operator"]
        val = c["value"]
        if key == "recommendation":
            actual = rec
            if op == "==" and actual != val:   return False
            if op == "in" and actual not in val: return False
        else:
            actual = ind.get(key)
            if actual is None:                    return False
            if op == "<"  and not (actual < val):  return False
            if op == "<=" and not (actual <= val): return False
            if op == ">"  and not (actual > val):  return False
            if op == ">=" and not (actual >= val): return False
            if op == "==" and actual != val:       return False
    return True


# ---------------------------------------------------------------------------
# Synchronous fetch (runs inside executor)
# ---------------------------------------------------------------------------

def _fetch_sync(symbols: list[str], interval: str) -> tuple[list[dict], list[dict]]:
    """
    Call the TradingView screener API for the given symbols and interval.
    Returns (results, errors).
    """
    suffix  = INTERVAL_SUFFIX.get(interval, "")
    columns = [f"{root}{suffix}" for root in _INDICATOR_ROOTS]

    # Optional session cookie for real-time data
    tv_session = os.environ.get("TV_SESSION_ID")
    cookies    = {"sessionid": tv_session} if tv_session else None

    try:
        kwargs = {"cookies": cookies} if cookies else {}
        _count, df = (
            Query()
            .select("name", "exchange", *columns)
            .where(Column("name").isin(symbols))
            .limit(len(symbols) + 10)
            .get_scanner_data(**kwargs)
        )
    except Exception as exc:
        # API-level failure — report all symbols as errored
        return [], [{"symbol": s, "error": str(exc)} for s in symbols]

    returned_symbols: set[str] = set()
    results: list[dict] = []

    for _, row in df.iterrows():
        name     = row.get("name")
        exchange = row.get("exchange", "")
        close    = _clean(row.get(f"close{suffix}"))
        rec_score= _clean(row.get(f"Recommend.All{suffix}"))
        returned_symbols.add(name)

        ind          = _build_indicators(row.to_dict(), suffix, close)
        rec          = _score_to_recommendation(rec_score)
        bull, bear, neutral = _count_signals(ind, ind.get("RSI"))

        results.append({
            "symbol":         name,
            "exchange":       exchange,
            "interval":       interval,
            "recommendation": rec,
            "recommend_score": rec_score,
            "summary":        {"buy": bull, "sell": bear, "neutral": neutral},
            "indicators":     ind,
        })

    # Symbols not returned by TV → report as errors
    errors = [
        {"symbol": s, "error": "No data returned from TradingView screener"}
        for s in symbols
        if s not in returned_symbols
    ]
    return results, errors


# ---------------------------------------------------------------------------
# Service class
# ---------------------------------------------------------------------------

class ScreenerService:

    async def get_indicators(self, symbol: str, interval: str = "1d") -> dict:
        """Fetch indicators for a single symbol."""
        results, errors = await asyncio.get_event_loop().run_in_executor(
            _executor, _fetch_sync, [symbol], interval
        )
        if errors:
            raise RuntimeError(errors[0]["error"])
        if not results:
            raise RuntimeError(f"No data returned for {symbol}")
        return results[0]

    async def scan(self, symbols: list[str], criteria: list, interval: str = "1d") -> dict:
        """
        Fetch indicators for all symbols in one API call, then apply criteria.
        Criteria are ANDed (all must pass).  Empty criteria → return all.
        """
        results, errors = await asyncio.get_event_loop().run_in_executor(
            _executor, _fetch_sync, symbols, interval
        )
        matches = [r for r in results if not criteria or _check_criteria(r, criteria)]
        return {
            "scanned": len(symbols),
            "matched": len(matches),
            "matches": matches,
            "errors":  errors,
        }

    def get_presets(self) -> list:
        return PRESETS


screener_service = ScreenerService()
