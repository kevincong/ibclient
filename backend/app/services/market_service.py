from app.core.contracts import contracts
from app.core.errors import MarketDataError
from app.core.ib_connection import ib_connection, ib_request
from app.core.market_data import market_data, market_depth
from app.core.polling import poll_until

# Snapshot fields arrive asynchronously after a subscription starts; poll and
# return as soon as the data lands (instant on a warm subscription, typically
# a few hundred ms on a cold one), with this as the ceiling.
SNAPSHOT_TIMEOUT = 1.5
SHORTABLE_TIMEOUT = 0.5
HISTORY_TIMEOUT = 30.0


def valid_price(value) -> bool:
    """Reject None, NaN (nan != nan), and non-positive prices."""
    return value is not None and value == value and value > 0


def _first_valid(*values):
    return next((float(v) for v in values if valid_price(v)), None)


def _ticker_price(ticker):
    return _first_valid(ticker.marketPrice(), ticker.last, ticker.close)


class MarketService:
    def __init__(self) -> None:
        # Contract details don't change intraday: one IB round-trip per symbol.
        self._info_cache: dict[str, dict] = {}

    async def get_contract_info(self, symbol: str) -> dict:
        """Static facts about a stock: its type (``COMMON``, ``ETF``, ``ADR``,
        ...), industry classification, and listing. Lets algos skip ETFs and
        avoid stacking positions in one industry."""
        cached = self._info_cache.get(symbol)
        if cached is not None:
            return cached
        contract = await contracts.stock(symbol)
        ib = ib_connection.get_ib()
        details = await ib_request(
            ib.reqContractDetailsAsync(contract), f"contract details for {symbol}"
        )
        if not details:
            raise MarketDataError(f"No contract details for {symbol}")
        d = details[0]
        info = {
            "symbol": symbol,
            "conId": contract.conId,
            "longName": d.longName,
            "stockType": d.stockType or None,
            "industry": d.industry or None,
            "category": d.category or None,
            "subcategory": d.subcategory or None,
            "primaryExchange": d.contract.primaryExchange if d.contract else None,
        }
        self._info_cache[symbol] = info
        return info

    async def get_contract_price(self, contract) -> float:
        """Live/delayed price for a qualified contract."""
        async with market_data.ticker(contract) as ticker:
            await poll_until(lambda: _ticker_price(ticker) is not None, SNAPSHOT_TIMEOUT)
            price = _ticker_price(ticker)
        if price is None:
            raise MarketDataError(f"Could not get price for {contract.symbol}")
        return price

    async def get_price(self, symbol: str) -> float:
        """Current market price for a symbol.

        Prefers a live/delayed quote; falls back to the most recent historical
        bar close when no streaming quote is available (e.g. no market-data
        subscription, or extended/overnight hours).
        """
        return await self.get_contract_price_or_last(await contracts.stock(symbol))

    async def get_contract_price_or_last(self, contract) -> float:
        """Live/delayed price, else the latest 1-min bar close (weekends,
        overnight, symbols without a streaming feed)."""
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
        async with market_data.ticker(contract) as ticker:
            await poll_until(
                lambda: valid_price(ticker.bid) and valid_price(ticker.ask), SNAPSHOT_TIMEOUT
            )
            bid = _first_valid(ticker.bid)
            ask = _first_valid(ticker.ask)
            last = _ticker_price(ticker)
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

    async def get_depth(self, symbol: str, num_rows: int = 5, smart_depth: bool = True) -> dict:
        """Level 2 order book snapshot: top ``num_rows`` price levels per side.

        ``smart_depth`` aggregates depth across exchanges into one book (IBKR
        SMART Depth); requires the account to have at least one market-depth
        subscription (e.g. NYSE ArcaBook or Nasdaq TotalView). The depth
        stream is shared and lingers briefly between polls, so an algo polling
        every 1-2s holds one depth line instead of re-subscribing each time
        (IBKR allows only a few concurrent depth subscriptions).
        """
        contract = await contracts.stock(symbol)
        async with market_depth.ticker(contract, num_rows, smart_depth) as ticker:
            await poll_until(lambda: bool(ticker.domBids and ticker.domAsks), SNAPSHOT_TIMEOUT)
            bids = [
                {"price": float(lvl.price), "size": float(lvl.size)}
                for lvl in list(ticker.domBids)[:num_rows]
                if valid_price(lvl.price)
            ]
            asks = [
                {"price": float(lvl.price), "size": float(lvl.size)}
                for lvl in list(ticker.domAsks)[:num_rows]
                if valid_price(lvl.price)
            ]

        if not bids and not asks:
            raise MarketDataError(
                f"No market depth for {symbol} — check that the account has a "
                "Level 2 depth subscription (e.g. NYSE ArcaBook / Nasdaq TotalView)"
            )
        return {"symbol": symbol, "bids": bids, "asks": asks}

    async def get_history(
        self, symbol: str, bar_size: str = "5 mins", duration: str = "2 D", use_rth: bool = False
    ) -> list:
        """Historical bars for a symbol, oldest first."""
        contract = await contracts.stock(symbol)
        return await self._history(contract, bar_size, duration, use_rth)

    async def _history(self, contract, bar_size: str, duration: str, use_rth: bool) -> list:
        ib = ib_connection.get_ib()
        # reqHistoricalDataAsync has its own timeout (returns [] and cancels the
        # request); the outer ceiling only guards against it never resolving.
        bars = await ib_request(
            ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",
                durationStr=duration,
                barSizeSetting=bar_size,
                whatToShow="TRADES",
                useRTH=use_rth,
                formatDate=1,
                timeout=HISTORY_TIMEOUT,
            ),
            f"historical data for {contract.symbol}",
            timeout=HISTORY_TIMEOUT + 5,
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
            for b in bars or []
        ]

    async def _last_bar_close(self, contract):
        """Most recent valid 1-min bar close (incl. extended hours), or None."""
        bars = await self._history(contract, "1 min", "1 D", use_rth=False)
        return next((float(b["close"]) for b in reversed(bars) if valid_price(b["close"])), None)

    async def is_shortable(self, contract) -> bool:
        """Whether a stock can be sold short, defaulting to True when unknown.

        Generic tick 236 reports shortable share counts; only an explicit
        "no shares available" answer counts as not shortable. (The field
        starts as NaN, not None, so "unknown" must be tested as NaN.)
        """
        try:
            async with market_data.ticker(contract) as ticker:
                await poll_until(
                    lambda: ticker.shortableShares == ticker.shortableShares, SHORTABLE_TIMEOUT
                )
                shares = ticker.shortableShares
        except Exception:
            return True
        known = shares is not None and shares == shares
        return not (known and shares <= 0)


market_service = MarketService()
