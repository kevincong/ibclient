import asyncio
from typing import Callable

from app.core.contracts import contracts
from app.core.errors import MarketDataError
from app.core.ib_connection import ib_connection

# Snapshot fields arrive asynchronously after reqMktData; instead of a fixed
# worst-case sleep, poll and return as soon as the data lands (typically a few
# hundred ms) with the old fixed delay as the timeout ceiling.
SNAPSHOT_TIMEOUT = 1.5
SNAPSHOT_POLL = 0.1
SHORTABLE_TIMEOUT = 0.5


def valid_price(value) -> bool:
    """Reject None, NaN (nan != nan), and non-positive prices."""
    return value is not None and value == value and value > 0


async def poll_until(done: Callable[[], bool], timeout: float,
                     interval: float = SNAPSHOT_POLL) -> bool:
    """Sleep-poll until ``done()`` is true or ``timeout`` elapses; returns
    whether it became true."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        await asyncio.sleep(interval)
        if done():
            return True
        if loop.time() >= deadline:
            return False


def _first_valid(*values):
    return next((float(v) for v in values if valid_price(v)), None)


class MarketService:
    async def get_contract_price(self, contract) -> float:
        """Live/delayed snapshot price for a qualified contract.

        Returns as soon as any usable price arrives instead of always paying
        the full snapshot timeout.
        """
        ib = ib_connection.get_ib()
        ticker = ib.reqMktData(contract, '', False, False)
        try:
            await poll_until(
                lambda: _first_valid(ticker.marketPrice(), ticker.last, ticker.close) is not None,
                SNAPSHOT_TIMEOUT,
            )
        finally:
            ib.cancelMktData(contract)
        price = _first_valid(ticker.marketPrice(), ticker.last, ticker.close)
        if price is None:
            raise MarketDataError(f"Could not get price for {contract.symbol}")
        return price

    async def get_price(self, symbol: str) -> float:
        """Current market price for a symbol.

        Prefers a live/delayed snapshot; falls back to the most recent
        historical bar close when no streaming quote is available (e.g. no
        market-data subscription, or extended/overnight hours).
        """
        contract = await contracts.stock(symbol)
        try:
            return await self.get_contract_price(contract)
        except MarketDataError:
            last = await self._last_bar_close(contract)
            if last is None:
                raise
            return last

    async def get_quote(self, symbol: str) -> dict:
        return await self.get_contract_quote(await contracts.stock(symbol))

    async def get_contract_quote(self, contract) -> dict:
        """Live bid/ask/last snapshot for marketable-limit pricing.

        Exposing the touch lets clients buy at the ask and sell at the bid
        instead of chasing a stale "last" (which tracks the wrong side of a
        wide book in thin sessions). Fields may be None when the venue isn't
        publishing that side; ``last`` falls back to the mid, then the most
        recent 1-min bar close, so the quote is never completely empty.
        """
        ib = ib_connection.get_ib()

        # Return as soon as both sides of the book have arrived (typically a
        # few hundred ms). Quote latency sits on every algo order path.
        ticker = ib.reqMktData(contract, "", False, False)
        try:
            await poll_until(
                lambda: valid_price(ticker.bid) and valid_price(ticker.ask), SNAPSHOT_TIMEOUT
            )
        finally:
            ib.cancelMktData(contract)
        bid = _first_valid(ticker.bid)
        ask = _first_valid(ticker.ask)
        last = _first_valid(ticker.marketPrice(), ticker.last, ticker.close)
        if last is None:
            if bid and ask:
                last = round((bid + ask) / 2, 4)
            else:
                last = await self._last_bar_close(contract)

        spread_pct = None
        if bid and ask and ask >= bid:
            spread_pct = (ask - bid) / ((ask + bid) / 2)

        return {
            "symbol": contract.symbol,
            "bid": bid,
            "ask": ask,
            "last": last,
            "spread_pct": spread_pct,
        }

    async def get_depth(self, symbol: str, num_rows: int = 5,
                        smart_depth: bool = True) -> dict:
        """Level 2 order book snapshot: top ``num_rows`` price levels per side.

        ``smart_depth`` aggregates depth across exchanges into one book (IBKR
        SMART Depth); requires the account to have at least one market-depth
        subscription (e.g. NYSE ArcaBook or Nasdaq TotalView). The snapshot is
        taken by subscribing, waiting for both sides of the book to populate,
        and unsubscribing — algos poll this at a 1-2s cadence, which stays far
        under IBKR's depth-request pacing limits for a couple of symbols.
        """
        ib = ib_connection.get_ib()
        contract = await contracts.stock(symbol)

        ticker = ib.reqMktDepth(contract, numRows=num_rows, isSmartDepth=smart_depth)
        try:
            await poll_until(lambda: bool(ticker.domBids and ticker.domAsks), SNAPSHOT_TIMEOUT)
            bids = [
                {"price": float(l.price), "size": float(l.size)}
                for l in (ticker.domBids or []) if valid_price(l.price)
            ]
            asks = [
                {"price": float(l.price), "size": float(l.size)}
                for l in (ticker.domAsks or []) if valid_price(l.price)
            ]
        finally:
            ib.cancelMktDepth(contract, isSmartDepth=smart_depth)

        if not bids and not asks:
            raise MarketDataError(
                f"No market depth for {symbol} — check that the account has a "
                "Level 2 depth subscription (e.g. NYSE ArcaBook / Nasdaq TotalView)"
            )
        return {"symbol": symbol, "bids": bids, "asks": asks}

    async def get_history(self, symbol: str, bar_size: str = "5 mins",
                          duration: str = "2 D", use_rth: bool = False) -> list:
        """Historical bars for a symbol, oldest first."""
        contract = await contracts.stock(symbol)
        return await self._history(contract, bar_size, duration, use_rth)

    async def _history(self, contract, bar_size: str, duration: str, use_rth: bool) -> list:
        ib = ib_connection.get_ib()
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

    async def _last_bar_close(self, contract):
        """Most recent valid 1-min bar close (incl. extended hours), or None."""
        bars = await self._history(contract, "1 min", "1 D", use_rth=False)
        return next((float(b["close"]) for b in reversed(bars) if valid_price(b["close"])), None)

    async def is_shortable(self, contract) -> bool:
        """Whether a stock can be sold short, defaulting to True when unknown.

        Generic tick 236 reports shortable share counts; only an explicit
        "no shares available" answer counts as not shortable.
        """
        try:
            ib = ib_connection.get_ib()
            ticker = ib.reqMktData(contract, '236', False, False)
            try:
                await poll_until(lambda: ticker.shortableShares is not None, SHORTABLE_TIMEOUT)
            finally:
                ib.cancelMktData(contract)
            return not (ticker.shortableShares is not None and ticker.shortableShares <= 0)
        except Exception:
            return True  # Default to True if check fails


market_service = MarketService()
