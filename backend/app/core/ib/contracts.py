import asyncio
import logging
from datetime import date

from ib_async import Contract, Future, Index, Option, Stock

from app.core import market_calendar
from app.core.errors import NotFoundError
from app.core.ib.ib_connection import ib_connection, ib_request
from app.core.market.futures import FutureContract, Market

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
        # (symbol, expiry, tradingClass) -> the strikes IB lists for that expiration
        self._expiry_strikes: dict[tuple, list[float]] = {}
        # (futures root, expired too) -> (day asked, its chain); conId -> the qualified IB contract
        self._future_chains: dict[tuple[str, bool], tuple[date, list[FutureContract]]] = {}
        self._futures: dict[int, Contract] = {}

    async def stock(self, symbol: str, exchange: str = "SMART") -> Stock:
        """Qualified stock contract routed to ``exchange``.

        qualifyContracts resets the exchange to the primary listing, so the
        requested route (e.g. OVERNIGHT) is re-applied after qualification.
        """
        key = (symbol, exchange)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        ib = ib_connection.server_ib("contract lookups are unavailable")
        contract = Stock(symbol, exchange, "USD")
        await ib_request(ib.qualifyContractsAsync(contract), f"contract lookup for {symbol}")
        if not contract.conId:
            raise NotFoundError(f"Unknown or ambiguous stock symbol: {symbol}")
        contract.exchange = exchange
        self._cache[key] = contract
        return contract

    async def index(self, symbol: str, exchange: str = "CBOE") -> Index:
        """Qualified index contract (IB secType IND), e.g. VIX, VIX3M or
        VIX9D on CBOE. Indexes have history (TRADES bars, no volume) but
        can't be traded."""
        key = ("IND", symbol, exchange)
        cached = self._cache.get(key)
        if cached is not None:
            return cached  # type: ignore[return-value]
        ib = ib_connection.server_ib("contract lookups are unavailable")
        contract = Index(symbol, exchange, "USD")
        await ib_request(ib.qualifyContractsAsync(contract), f"index lookup for {symbol}")
        if not contract.conId:
            raise NotFoundError(f"Unknown index {symbol} on {exchange}")
        self._cache[key] = contract  # type: ignore[assignment]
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
            ib = ib_connection.server_ib("contract lookups are unavailable")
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

    async def expiry_strikes(
        self, symbol: str, expiry: str, trading_class: str = "", multiplier: str = "100"
    ) -> list[float]:
        """The strikes IB lists for one expiration, sorted (cached). The
        option chain only gives the union over all expirations, and a weekly
        a month out often trades $5 apart where the union is $1 apart, so
        strikes must be screened on the expiration's own grid. One
        contract-details request for all of its calls, which also fills the
        contract cache for them."""
        key = (symbol, expiry, trading_class)
        cached = self._expiry_strikes.get(key)
        if cached is not None:
            return cached
        ib = ib_connection.server_ib("contract lookups are unavailable")
        request = Option(
            symbol,
            expiry,
            right="C",
            exchange="SMART",
            multiplier=multiplier,
            currency="USD",
            tradingClass=trading_class,
        )
        details = await ib_request(
            ib.reqContractDetailsAsync(request), f"strikes of {symbol} {expiry}"
        )
        strikes = set()
        for d in details or []:
            contract = d.contract
            if not contract or contract.secType != "OPT" or not contract.strike:
                continue
            strikes.add(float(contract.strike))
            contract.exchange = "SMART"
            self._options.setdefault(
                (symbol, expiry, float(contract.strike), "C", trading_class),
                (contract, _market_rule(d, "SMART")),
            )
        if strikes:  # an empty answer is not cached: ask again next time
            self._expiry_strikes[key] = sorted(strikes)
        return sorted(strikes)

    async def future_chain(self, m: Market, expired: bool = False) -> list[FutureContract]:
        """Every live contract of a futures market, by expiry, from IB's contract details: asked
        once a day (a new contract is listed as one expires), an empty answer not cached. Also
        fills the conId cache that ``future`` reads. ``expired``: the ones IB still lists after
        their expiry too (about two years back, probed 12-27), for building history."""
        today = market_calendar.now_ny().date()
        cached = self._future_chains.get((m.root, expired))
        if cached is not None and cached[0] == today:
            return cached[1]
        ib = ib_connection.server_ib("contract lookups are unavailable")
        request = Future(
            m.symbol,
            exchange=m.exchange,
            currency="USD",
            tradingClass=m.trading_class,
            includeExpired=expired,
        )
        details = await ib_request(ib.reqContractDetailsAsync(request), f"futures of {m.root}")
        chain = []
        for d in details or []:
            c = d.contract
            if not c or c.secType != "FUT" or c.tradingClass != m.trading_class:
                continue
            expiry = _ib_date(c.lastTradeDate or c.lastTradeDateOrContractMonth)
            if expiry is None:
                continue
            self._futures[c.conId] = c
            chain.append(
                FutureContract(
                    con_id=c.conId,
                    root=m.root,
                    local_symbol=c.localSymbol,
                    expiry=expiry,
                    multiplier=float(c.multiplier or 0),
                    min_tick=float(d.minTick or 0),
                    exchange=c.exchange,
                    trading_class=c.tradingClass,
                )
            )
        chain.sort(key=lambda c: c.expiry)
        if chain:
            self._future_chains[(m.root, expired)] = (today, chain)
        return chain

    async def future(self, con_id: int) -> Contract:
        """The qualified futures contract with this conId (cached; one IB lookup otherwise)."""
        cached = self._futures.get(con_id)
        if cached is not None:
            return cached
        ib = ib_connection.server_ib("contract lookups are unavailable")
        details = await ib_request(
            ib.reqContractDetailsAsync(Contract(conId=con_id, includeExpired=True)),
            f"contract {con_id}",
        )
        matches = [d.contract for d in details or [] if d.contract and d.contract.secType == "FUT"]
        if len(matches) != 1:
            raise NotFoundError(f"No futures contract with conId {con_id}")
        self._futures[con_id] = matches[0]
        return matches[0]

    def option_market_rule(self, contract) -> int | None:
        """Market rule id (price increments) of a cached option contract."""
        return next((rule for c, rule in self._options.values() if c.conId == contract.conId), None)


def _ib_date(text: str | None) -> date | None:
    """IB's YYYYMMDD (a month alone, YYYYMM, is no date: None)."""
    text = (text or "").strip()
    if len(text) < 8:
        return None
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None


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
