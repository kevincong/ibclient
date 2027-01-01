"""The order that trades now, whatever the session: a market order in RTH, otherwise a
marketable limit off the touch with ``outsideRth`` (IB rejects market orders outside RTH,
and a market order sent then rests until the open), routed to the overnight venue in the
overnight session (``app/core/orders/routing.py``). Used by position closes and quick orders."""

from copy import copy

from ib_async import LimitOrder, MarketOrder

from app.core.errors import MarketDataError
from app.core.orders import routing
from app.core.orders.price_ticks import round_to_tick
from app.services.market.market_service import market_service

# How far through the touch a marketable limit outside RTH is priced.
EXT_HOURS_SLIPPAGE_PCT = 0.005


def routed(contract, session: str):
    """A copy of ``contract`` routed for ``session`` (positions' contracts arrive
    without a routable exchange; the ib_async-owned object isn't mutated)."""
    out = copy(contract)
    out.exchange = routing.overnight_venue() if session == "OVERNIGHT" else "SMART"
    return out


async def session_order(contract, action: str, quantity: float, session: str):
    """(order, "MARKET" | "LIMIT", limit price or None) for ``session``.

    RTH: a plain market order. Otherwise (extended, overnight, or closed, where it
    queues for the next session) a marketable limit priced off the touch with
    ``outsideRth`` set."""
    if session == "RTH":
        return MarketOrder(action, quantity), "MARKET", None

    # Price off the SMART (consolidated) quote even when routing to the OVERNIGHT
    # venue: market data on the OVERNIGHT exchange needs its own subscription (error
    # 10168 without it), which left every overnight close without a price.
    quote_contract = copy(contract)
    quote_contract.exchange = "SMART"
    quote = await market_service.get_contract_quote(quote_contract)
    if action == "SELL":
        ref = quote["bid"] or quote["last"]
        factor = 1 - EXT_HOURS_SLIPPAGE_PCT
    else:
        ref = quote["ask"] or quote["last"]
        factor = 1 + EXT_HOURS_SLIPPAGE_PCT
    if not ref:
        raise MarketDataError(f"No quote to price the {action} order for {contract.symbol}")
    # Round toward the aggressive side so the limit stays marketable.
    limit_price = round_to_tick(ref * factor, "down" if action == "SELL" else "up")
    order = LimitOrder(action, quantity, limit_price)
    order.outsideRth = True
    order.includeEarly = routing.include_early(contract.exchange, True)
    return order, "LIMIT", limit_price
