import asyncio

from ib_async import ScannerSubscription

from app.core.config import load_config
from app.core.errors import MarketDataError, UpstreamTimeoutError
from app.core.ib_connection import ib_connection, ib_request


class WatchlistService:
    def __init__(self):
        # IBKR allows a limited number of concurrent scanner subscriptions;
        # serialize them so bursts of requests don't trip the limit.
        self._scanner_lock = asyncio.Lock()

    def reload_config(self):
        """Reload configuration from file."""
        load_config(force_reload=True)

    def get_watchlist(self, name: str) -> list:
        """Symbols in the named watchlist (e.g. 'rsi'); empty if unknown."""
        return self.get_all_watchlists().get(name, [])

    def get_all_watchlists(self) -> dict:
        """All configured watchlists."""
        return load_config().get("watchlists", {})

    def list_watchlist_names(self) -> list:
        """Available watchlist names."""
        return list(self.get_all_watchlists().keys())

    async def _scan(self, scan_code: str, limit: int, location: str) -> list:
        """Run an IBKR market scanner and return ranked, de-duplicated symbols."""
        async with self._scanner_lock:
            ib = ib_connection.get_ib()
            sub = ScannerSubscription(
                instrument="STK",
                locationCode=location,
                scanCode=scan_code,
                numberOfRows=limit,
            )
            try:
                scan_data = await ib_request(ib.reqScannerDataAsync(sub), f"{scan_code} scanner")
            except UpstreamTimeoutError:
                raise
            except Exception as e:
                raise MarketDataError(f"Scanner request failed: {e}") from e
            return list(dict.fromkeys(row.contractDetails.contract.symbol for row in scan_data))

    async def get_most_active(self, limit: int = 20, location: str = "STK.US.MAJOR") -> list:
        """IBKR's most-active US stocks, ordered by scanner ranking."""
        return await self._scan("MOST_ACTIVE", limit, location)

    async def get_top_trade_rate(self, limit: int = 20, location: str = "STK.US") -> list:
        """IBKR's 'Top Trade Rate' US stocks, ordered by scanner ranking."""
        return await self._scan("TOP_TRADE_RATE", limit, location)


watchlist_service = WatchlistService()
