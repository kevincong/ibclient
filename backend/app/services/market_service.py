from ib_async import Stock

from app.core.ib_connection import ib_connection
from app.services.order_service import order_service


class MarketService:
    async def get_price(self, symbol: str) -> float:
        """Current market price for a symbol.

        Prefers a live/delayed snapshot; falls back to the most recent
        historical bar close when no streaming quote is available (e.g. no
        market-data subscription, or extended/overnight hours).
        """
        try:
            return await order_service.get_stock_price(symbol)
        except Exception:
            bars = await self.get_history(symbol, bar_size="1 min", duration="1 D", use_rth=False)
            for bar in reversed(bars):
                close = bar.get("close")
                if close and close == close and close > 0:  # skip None/NaN/<=0
                    return float(close)
            raise

    async def get_history(self, symbol: str, bar_size: str = "5 mins",
                          duration: str = "2 D", use_rth: bool = False) -> list:
        """Historical bars for a symbol, oldest first."""
        ib = ib_connection.get_ib()
        contract = Stock(symbol, "SMART", "USD")
        await ib.qualifyContractsAsync(contract)

        bars = await ib.reqHistoricalDataAsync(
            contract,
            endDateTime="",
            durationStr=duration,
            barSizeSetting=bar_size,
            whatToShow="TRADES",
            useRTH=use_rth,
            formatDate=1,
        )
        return [
            {
                "date": str(b.date),
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "volume": b.volume,
            }
            for b in bars
        ]


market_service = MarketService()
