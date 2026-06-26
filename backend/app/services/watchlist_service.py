import asyncio
import json
import os

from ib_async import ScannerSubscription

from app.core.ib_connection import ib_connection


class WatchlistService:
    def __init__(self):
        self.config = self._load_config()
        self._scanner_lock = asyncio.Lock()

    def _load_config(self) -> dict:
        config_path = os.path.join(os.path.dirname(__file__), '..', '..', 'config.json')
        with open(config_path, 'r') as f:
            return json.load(f)

    def reload_config(self):
        """Reload configuration from file."""
        self.config = self._load_config()

    def get_watchlist(self, name: str) -> list:
        """
        Get symbols from a named watchlist.

        Args:
            name: The name of the watchlist (e.g., 'rsi')

        Returns:
            List of symbol strings
        """
        watchlists = self.config.get('watchlists', {})
        return watchlists.get(name, [])

    def get_all_watchlists(self) -> dict:
        """Get all configured watchlists."""
        return self.config.get('watchlists', {})

    def list_watchlist_names(self) -> list:
        """Get list of available watchlist names."""
        return list(self.config.get('watchlists', {}).keys())

    async def get_most_active(self, limit: int = 20, location: str = "STK.US.MAJOR") -> list:
        """Fetch IBKR's most-active stocks via market scanner, ordered by ranking."""
        async with self._scanner_lock:
            ib = ib_connection.get_ib()
            sub = ScannerSubscription(
                instrument="STK",
                locationCode=location,
                scanCode="MOST_ACTIVE",
                numberOfRows=limit,
            )
            scan_data = await ib.reqScannerDataAsync(sub)
            return list(dict.fromkeys(row.contractDetails.contract.symbol for row in scan_data))

    async def get_top_trade_rate(self, limit: int = 20, location: str = "STK.US") -> list:
        """Fetch IBKR's 'Top Trade Rate' watchlist via market scanner, ordered by ranking."""
        async with self._scanner_lock:
            ib = ib_connection.get_ib()
            sub = ScannerSubscription(
                instrument="STK",
                locationCode=location,
                scanCode="TOP_TRADE_RATE",
                numberOfRows=limit,
            )
            scan_data = await ib.reqScannerDataAsync(sub)
            return list(dict.fromkeys(row.contractDetails.contract.symbol for row in scan_data))


watchlist_service = WatchlistService()
