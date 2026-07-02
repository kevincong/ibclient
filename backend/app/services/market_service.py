import asyncio

from app.core.ib_connection import ib_connection
from app.services.order_service import order_service, SNAPSHOT_TIMEOUT, SNAPSHOT_POLL


def _valid(value) -> bool:
    return value is not None and value == value and value > 0  # not None/NaN/<=0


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

    async def get_quote(self, symbol: str) -> dict:
        """Live bid/ask/last snapshot for marketable-limit pricing.

        Exposing the touch lets clients buy at the ask and sell at the bid
        instead of chasing a stale "last" (which tracks the wrong side of a
        wide book in thin sessions). Fields may be None when the venue isn't
        publishing that side; ``last`` falls back to the most recent 1-min bar
        close so the quote is never completely empty.
        """
        ib = ib_connection.get_ib()
        contract = await order_service.get_qualified_contract(symbol)

        # Poll the ticker and return as soon as both sides of the book have
        # arrived (typically a few hundred ms) instead of always paying the
        # full snapshot timeout. Quote latency sits on every algo order path.
        ticker = ib.reqMktData(contract, "", False, False)
        bid = ask = None
        try:
            deadline = asyncio.get_event_loop().time() + SNAPSHOT_TIMEOUT
            while asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(SNAPSHOT_POLL)
                bid = float(ticker.bid) if _valid(ticker.bid) else None
                ask = float(ticker.ask) if _valid(ticker.ask) else None
                if bid and ask:
                    break
        finally:
            ib.cancelMktData(contract)
        last = next(
            (float(v) for v in (ticker.marketPrice(), ticker.last, ticker.close) if _valid(v)),
            None,
        )
        if last is None:
            if bid and ask:
                last = round((bid + ask) / 2, 4)
            else:
                bars = await self.get_history(
                    symbol, bar_size="1 min", duration="1 D", use_rth=False
                )
                for bar in reversed(bars):
                    if _valid(bar.get("close")):
                        last = float(bar["close"])
                        break

        spread_pct = None
        if bid and ask and ask >= bid:
            spread_pct = (ask - bid) / ((ask + bid) / 2)

        return {
            "symbol": symbol,
            "bid": bid,
            "ask": ask,
            "last": last,
            "spread_pct": spread_pct,
        }

    async def get_history(self, symbol: str, bar_size: str = "5 mins",
                          duration: str = "2 D", use_rth: bool = False) -> list:
        """Historical bars for a symbol, oldest first."""
        ib = ib_connection.get_ib()
        contract = await order_service.get_qualified_contract(symbol)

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
