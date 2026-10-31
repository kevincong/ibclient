from ib_async import Stock

from app.core.errors import NotFoundError
from app.core.ib_connection import ib_connection, ib_request


class ContractCache:
    """Qualified stock contracts, cached per (symbol, route).

    Qualification is an IB round-trip on every price/quote/order call; a
    symbol's conId doesn't change intraday, so it's resolved once.
    """

    def __init__(self):
        self._cache: dict[tuple, Stock] = {}

    async def stock(self, symbol: str, exchange: str = "SMART") -> Stock:
        """Qualified stock contract routed to ``exchange``.

        qualifyContracts resets the exchange to the primary listing, so the
        requested route (e.g. OVERNIGHT) is re-applied after qualification.
        """
        key = (symbol, exchange)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        ib = ib_connection.get_ib()
        contract = Stock(symbol, exchange, "USD")
        await ib_request(ib.qualifyContractsAsync(contract), f"contract lookup for {symbol}")
        if not contract.conId:
            raise NotFoundError(f"Unknown or ambiguous stock symbol: {symbol}")
        contract.exchange = exchange
        self._cache[key] = contract
        return contract


contracts = ContractCache()
