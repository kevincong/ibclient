"""Futures, read only: the markets the platform knows, each one's live contracts, which contract
is held today (``app/core/market/futures.active_contract``), a contract's bars and quote, and the
account's futures positions. No orders: those come with their own service, through
``order_ib()`` and ``day_loss.refuse_new``, once a strategy has earned them.

Quotes need the account's real-time CME data (IB error 354 without it): the quote then says
``data_type`` none / delayed and ``live`` false, as a stock's would.
"""

from app.core import market_calendar
from app.core.errors import BadRequestError, NotFoundError
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection
from app.core.ib.ib_numbers import num
from app.core.market import futures as fut
from app.services.market.market_service import _ib_end, market_service

BAR_SIZES = ("1 day", "1 hour", "30 mins", "5 mins", "1 min")


def _market(root: str) -> fut.Market:
    m = fut.market(root)
    if m is None:
        raise NotFoundError(f"Unknown futures market {root}: one of {', '.join(fut.MARKETS)}")
    return m


def _market_row(m: fut.Market) -> dict:
    return {
        "root": m.root,
        "symbol": m.symbol,
        "exchange": m.exchange,
        "tradingClass": m.trading_class,
        "sector": m.sector,
        "delivery": m.delivery,
        "months": m.months,
        "roll": {"days": m.roll_days, "before": m.roll_anchor},
        "proxy": m.proxy,
        "core": m.core,
        "yieldQuoted": m.yield_quoted,
    }


class FuturesService:
    def markets(self) -> list[dict]:
        return [_market_row(m) for m in fut.MARKETS.values()]

    async def chain(self, root: str, expired: bool = False) -> dict:
        m = _market(root)
        chain = await contracts.future_chain(m, expired)
        held = {c.con_id for c in fut.holdable(m, chain)}
        rows = []
        for c in chain:
            row = c.as_dict()
            row["held_month"] = c.con_id in held
            row["roll_day"] = fut.roll_day(m, c).isoformat() if c.con_id in held else None
            rows.append(row)
        return {"market": _market_row(m), "contracts": rows}

    async def active(self, root: str) -> dict:
        """The contract to hold today and the next one, with the held one's roll day."""
        m = _market(root)
        today = market_calendar.now_ny().date()
        hold, nxt = fut.active_contract(m, await contracts.future_chain(m), today)
        if hold is None:
            raise NotFoundError(f"IB lists no holdable {m.root} contract")
        return {
            "root": m.root,
            "day": today.isoformat(),
            "hold": hold.as_dict(),
            "roll_day": fut.roll_day(m, hold).isoformat(),
            "next": nxt.as_dict() if nxt else None,
        }

    async def history(
        self,
        con_id: int,
        bar_size: str = "1 day",
        duration: str = "1 Y",
        use_rth: bool = False,
        end: str | None = None,
    ) -> dict:
        """One contract's bars, ending at ``end`` (ISO date or datetime, New York time; default
        now: an expired contract's bars end at its expiry, so ask up to it). Before a contract
        traded IB pads its daily bars with flat, zero-volume ones: they are kept (``volume`` 0)
        and the data builder drops them."""
        if bar_size not in BAR_SIZES:
            raise BadRequestError(f"bar_size must be one of {', '.join(BAR_SIZES)}")
        contract = await contracts.future(con_id)
        bars = await market_service.get_contract_history(
            contract, bar_size, duration, use_rth, end=_ib_end(end)
        )
        return {"conId": con_id, "localSymbol": contract.localSymbol, "bars": bars}

    async def quote(self, con_id: int) -> dict:
        contract = await contracts.future(con_id)
        q = await market_service.get_contract_quote(contract)
        return {**q, "conId": con_id, "localSymbol": contract.localSymbol}

    def positions(self) -> list[dict]:
        """The account's futures positions (stock lists leave them out: a future shares no
        symbol with a stock here, but closes go by conId all the same)."""
        ib = ib_connection.get_ib()
        rows = []
        for item in ib.portfolio():
            c = item.contract
            if c.secType != "FUT":
                continue
            rows.append(
                {
                    "account": item.account,
                    "symbol": c.symbol,
                    "conId": c.conId,
                    "localSymbol": c.localSymbol,
                    "expiry": c.lastTradeDateOrContractMonth,
                    "multiplier": c.multiplier,
                    "position": num(item.position),
                    "avgCost": num(item.averageCost),
                    "marketPrice": num(item.marketPrice),
                    "marketValue": num(item.marketValue),
                    "unrealizedPNL": num(item.unrealizedPNL),
                    "realizedPNL": num(item.realizedPNL),
                }
            )
        rows.sort(key=lambda r: (r["symbol"], r["expiry"] or ""))
        return rows


futures_service = FuturesService()
