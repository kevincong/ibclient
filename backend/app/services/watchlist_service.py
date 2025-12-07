import json
import os


class WatchlistService:
    def __init__(self):
        self.config = self._load_config()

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

watchlist_service = WatchlistService()
