import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from tradingview_ta import TA_Handler, Interval

INTERVAL_MAP = {
    "1m": Interval.INTERVAL_1_MINUTE,
    "5m": Interval.INTERVAL_5_MINUTES,
    "15m": Interval.INTERVAL_15_MINUTES,
    "30m": Interval.INTERVAL_30_MINUTES,
    "1h": Interval.INTERVAL_1_HOUR,
    "2h": Interval.INTERVAL_2_HOURS,
    "4h": Interval.INTERVAL_4_HOURS,
    "1d": Interval.INTERVAL_1_DAY,
    "1W": Interval.INTERVAL_1_WEEK,
    "1M": Interval.INTERVAL_1_MONTH,
}

EXCHANGES = ["NASDAQ", "NYSE", "AMEX"]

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
        "description": "MACD line crossed above signal line",
        "criteria": [{"indicator": "macd_bullish", "operator": "==", "value": True}],
    },
    {
        "id": "macd_bearish",
        "name": "MACD Bearish",
        "description": "MACD line crossed below signal line",
        "criteria": [{"indicator": "macd_bearish", "operator": "==", "value": True}],
    },
    {
        "id": "above_ema200",
        "name": "Above EMA200",
        "description": "Price is above 200-period EMA (bullish trend)",
        "criteria": [{"indicator": "above_ema200", "operator": "==", "value": True}],
    },
    {
        "id": "below_ema200",
        "name": "Below EMA200",
        "description": "Price is below 200-period EMA (bearish trend)",
        "criteria": [{"indicator": "below_ema200", "operator": "==", "value": True}],
    },
    {
        "id": "strong_buy",
        "name": "Strong Buy",
        "description": "TradingView strong buy recommendation",
        "criteria": [{"indicator": "recommendation", "operator": "==", "value": "STRONG_BUY"}],
    },
    {
        "id": "strong_sell",
        "name": "Strong Sell",
        "description": "TradingView strong sell recommendation",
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


def _fetch_analysis_sync(symbol: str, interval_key: str) -> dict:
    """Blocking fetch of technical analysis, trying multiple exchanges."""
    interval = INTERVAL_MAP.get(interval_key, Interval.INTERVAL_1_DAY)
    last_error = None
    for exchange in EXCHANGES:
        try:
            handler = TA_Handler(
                symbol=symbol,
                screener="america",
                exchange=exchange,
                interval=interval,
            )
            analysis = handler.get_analysis()
            ind = analysis.indicators
            close = ind.get("close")
            ema20 = ind.get("EMA20")
            ema50 = ind.get("EMA50")
            ema200 = ind.get("EMA200")
            macd = ind.get("MACD.macd")
            macd_signal = ind.get("MACD.signal")
            return {
                "symbol": symbol,
                "exchange": exchange,
                "interval": interval_key,
                "recommendation": analysis.summary.get("RECOMMENDATION"),
                "summary": {
                    "buy": analysis.summary.get("BUY", 0),
                    "sell": analysis.summary.get("SELL", 0),
                    "neutral": analysis.summary.get("NEUTRAL", 0),
                },
                "indicators": {
                    "RSI": ind.get("RSI"),
                    "MACD": macd,
                    "MACD_signal": macd_signal,
                    "EMA20": ema20,
                    "EMA50": ema50,
                    "EMA200": ema200,
                    "close": close,
                    "volume": ind.get("volume"),
                    "BB_upper": ind.get("BB.upper"),
                    "BB_lower": ind.get("BB.lower"),
                    # Derived booleans
                    "macd_bullish": (macd is not None and macd_signal is not None and macd > macd_signal),
                    "macd_bearish": (macd is not None and macd_signal is not None and macd < macd_signal),
                    "above_ema200": (close is not None and ema200 is not None and close > ema200),
                    "below_ema200": (close is not None and ema200 is not None and close < ema200),
                    "ema20_above_ema50": (ema20 is not None and ema50 is not None and ema20 > ema50),
                    "ema20_below_ema50": (ema20 is not None and ema50 is not None and ema20 < ema50),
                },
            }
        except Exception as e:
            last_error = str(e)
            continue
    raise RuntimeError(f"Could not fetch data for {symbol}: {last_error}")


def _check_criteria(analysis: dict, criteria: list) -> bool:
    """Return True if analysis satisfies all criteria."""
    indicators = analysis["indicators"]
    recommendation = analysis["recommendation"]
    for criterion in criteria:
        indicator = criterion.get("indicator")
        operator = criterion.get("operator")
        value = criterion.get("value")
        if indicator == "recommendation":
            actual = recommendation
            if operator == "==" and actual != value:
                return False
            elif operator == "in" and actual not in value:
                return False
        else:
            actual = indicators.get(indicator)
            if actual is None:
                return False
            if operator == "<" and not (actual < value):
                return False
            elif operator == "<=" and not (actual <= value):
                return False
            elif operator == ">" and not (actual > value):
                return False
            elif operator == ">=" and not (actual >= value):
                return False
            elif operator == "==" and actual != value:
                return False
    return True


class ScreenerService:
    def __init__(self):
        self._executor = ThreadPoolExecutor(max_workers=10)

    async def get_indicators(self, symbol: str, interval: str = "1d") -> dict:
        """Get all technical indicators for a single symbol."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            self._executor,
            partial(_fetch_analysis_sync, symbol, interval),
        )

    async def _safe_fetch(self, symbol: str, interval: str) -> dict:
        try:
            return await self.get_indicators(symbol, interval)
        except Exception as e:
            return {"symbol": symbol, "error": str(e)}

    async def scan(self, symbols: list, criteria: list, interval: str = "1d") -> dict:
        """
        Scan symbols against criteria and return matching ones.

        criteria format:
            [{"indicator": "RSI", "operator": "<", "value": 30}, ...]
        """
        tasks = [self._safe_fetch(s, interval) for s in symbols]
        results = await asyncio.gather(*tasks)
        matches = []
        errors = []
        for result in results:
            if "error" in result:
                errors.append({"symbol": result["symbol"], "error": result["error"]})
            elif not criteria or _check_criteria(result, criteria):
                matches.append(result)
        return {
            "scanned": len(symbols),
            "matched": len(matches),
            "matches": matches,
            "errors": errors,
        }

    def get_presets(self) -> list:
        return PRESETS


screener_service = ScreenerService()
