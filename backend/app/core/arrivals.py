"""The quote at the moment an order is sent (its "arrival" quote).

Execution quality is measured against it: a fill's distance from the arrival
mid, in the spread the order saw. Only what the backend already streams is
read (``market_data.peek``): an algo asks ``/market/quote`` right before its
order, so the symbol's line is usually live; when it isn't, nothing is
requested and the arrival is unknown (None), so placing an order never waits.

Stock market and limit orders only (a bracket's entry, not its children): a
stop's quote at placement says nothing about where it triggered. Kept in
memory per (client id, order id), the key IB's executions carry, so a backend
restart forgets the arrivals of orders sent before it (their fills then show
none).
"""

import math
from collections import OrderedDict
from datetime import UTC, datetime

from app.core.market_data import market_data

STAMPED_TYPES = ("MKT", "LMT")
MAX_KEPT = 20_000  # a busy paper day sends a few thousand orders

_arrivals: OrderedDict[tuple[int, int], dict] = OrderedDict()


def _price(value) -> float | None:
    try:
        v = float(value)
    except TypeError, ValueError:
        return None
    return v if math.isfinite(v) and v > 0 else None


def quote(contract) -> dict | None:
    """{bid, ask, age_s} of the contract's streaming line, None without one
    or without a two-sided quote. ``age_s`` = seconds since the line's last
    update (a quiet name can be quoted correctly but long ago)."""
    ticker = market_data.peek(contract)
    if ticker is None:
        return None
    bid, ask = _price(getattr(ticker, "bid", None)), _price(getattr(ticker, "ask", None))
    if bid is None or ask is None or ask < bid:
        return None
    stamp = getattr(ticker, "time", None)
    age = None
    if isinstance(stamp, datetime) and stamp.tzinfo is not None:
        age = round(max(0.0, (datetime.now(UTC) - stamp).total_seconds()), 3)
    return {"bid": bid, "ask": ask, "age_s": age}


def place(ib, contract, order):
    """``ib.placeOrder`` that also keeps the arrival quote of a stock market
    or limit order. Returns the trade."""
    stamped = (
        getattr(contract, "secType", "STK") == "STK"
        and order.orderType in STAMPED_TYPES
        and not getattr(order, "parentId", 0)  # a bracket's take-profit rests: no arrival
    )
    arrival = quote(contract) if stamped else None  # read before the order can move it
    trade = ib.placeOrder(contract, order)
    if arrival is not None:
        client_id = getattr(getattr(ib, "client", None), "clientId", None)
        if client_id is not None:
            _arrivals[(int(client_id), int(trade.order.orderId))] = arrival
            while len(_arrivals) > MAX_KEPT:
                _arrivals.popitem(last=False)
    return trade


def lookup(client_id, order_id) -> dict | None:
    """The arrival quote of one of this backend's orders, None if unknown."""
    try:
        return _arrivals.get((int(client_id), int(order_id)))
    except TypeError, ValueError:
        return None


def fields(client_id, order_id) -> dict:
    """The execution-row fields: arrivalBid / arrivalAsk / arrivalAgeS (None = unknown)."""
    a = lookup(client_id, order_id) or {}
    return {
        "arrivalBid": a.get("bid"),
        "arrivalAsk": a.get("ask"),
        "arrivalAgeS": a.get("age_s"),
    }


def clear() -> None:
    _arrivals.clear()
