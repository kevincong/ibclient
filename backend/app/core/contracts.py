import asyncio
import logging

from ib_async import Option, Stock

from app.core.errors import NotFoundError
from app.core.ib_connection import ib_connection, ib_request

log = logging.getLogger(__name__)


class ContractCache:
    """Qualified stock contracts, cached per (symbol, route).

    Qualification is an IB round-trip on every price/quote/order call; a
    symbol's conId doesn't change intraday, so it's resolved once.
    """

    def __init__(self):
        self._cache: dict[tuple, Stock] = {}
        # (symbol, expiry, strike, right, tradingClass) -> (Option, marketRuleId)
        self._options: dict[tuple, tuple[Option, int | None]] = {}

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

    async def options(
        self,
        symbol: str,
        specs: list[tuple[str, float, str]],
        trading_class: str = "",
        multiplier: str = "100",
    ) -> list[Option | None]:
        """Qualified SMART-routed option contracts for ``(expiry, strike,
        right)`` specs, in order; None where IB knows no such option (the
        chain's strike list is a union over expirations, so not every strike
        exists for every expiry). One contract-details request per uncached
        contract, all in flight at once."""
        keys = [(symbol, e, float(k), r, trading_class) for e, k, r in specs]
        missing = list(dict.fromkeys(k for k in keys if k not in self._options))
        if missing:
            ib = ib_connection.get_ib()
            requests = [
                Option(
                    symbol,
                    e,
                    k,
                    r,
                    "SMART",
                    multiplier=multiplier,
                    currency="USD",
                    tradingClass=tc,
                )
                for symbol, e, k, r, tc in missing
            ]
            results = await ib_request(
                asyncio.gather(*(ib.reqContractDetailsAsync(c) for c in requests)),
                f"option contracts for {symbol}",
            )
            for key, details in zip(missing, results, strict=True):
                matches = [d for d in details or [] if d.contract and d.contract.secType == "OPT"]
                if len(matches) != 1:
                    if matches:
                        log.warning("Ambiguous option %s: %d matches", key, len(matches))
                    continue
                d = matches[0]
                contract = d.contract
                contract.exchange = "SMART"
                self._options[key] = (contract, _market_rule(d, "SMART"))
        return [self._options[k][0] if k in self._options else None for k in keys]

    def option_market_rule(self, contract) -> int | None:
        """Market rule id (price increments) of a cached option contract."""
        return next((rule for c, rule in self._options.values() if c.conId == contract.conId), None)


def _market_rule(details, exchange: str) -> int | None:
    """``marketRuleIds`` lines up with ``validExchanges``; take the rule of
    ``exchange`` (else the first)."""
    rules = [r for r in (details.marketRuleIds or "").split(",") if r.strip()]
    venues = (details.validExchanges or "").split(",")
    if not rules:
        return None
    try:
        return int(rules[venues.index(exchange)]) if exchange in venues else int(rules[0])
    except ValueError, IndexError:
        return None


contracts = ContractCache()
