"""The quote at the moment an order is sent (its "arrival" quote).

Execution quality is measured against it: a fill's distance from the arrival
mid, in the spread the order saw. Only what the backend already streams is
read (``market_data.peek``): an algo asks ``/market/quote`` right before its
order, so the symbol's line is usually live; when it isn't, nothing is
requested and the arrival is unknown (None), so placing an order never waits.

Stock market and limit orders only (a bracket's entry, not its children): a
stop's quote at placement says nothing about where it triggered. Kept in
memory per (client id, order id), the key IB's executions carry, and appended
to ``backtest/data/arrivals/<New York date>.jsonl``: the backend reloads on every
merged .py change, and on 2026-11-30 a reload at 08:56 emptied the memory, so
three pre-market orders' fills lost their arrival. A lookup that misses reads
today's and yesterday's files again when they changed (which also picks up the
MCP servers' orders, sent from their own processes). Writing never holds up or
breaks an order: a failed write is logged and the order goes out as before.
"""

import json
import logging
import math
import os
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.core.market_calendar import NY
from app.core.market_data import market_data, market_depth

log = logging.getLogger(__name__)

STAMPED_TYPES = ("MKT", "LMT")
MAX_KEPT = 20_000  # a busy paper day sends a few thousand orders
DIR = Path(__file__).resolve().parents[2] / "backtest" / "data" / "arrivals"

_arrivals: OrderedDict[tuple[int, int], dict] = OrderedDict()
_read: dict[str, float] = {}  # file -> mtime when last read


def _price(value) -> float | None:
    try:
        v = float(value)
    except TypeError, ValueError:
        return None
    return v if math.isfinite(v) and v > 0 else None


def _age(ticker) -> float | None:
    stamp = getattr(ticker, "time", None)
    if isinstance(stamp, datetime) and stamp.tzinfo is not None:
        return round(max(0.0, (datetime.now(UTC) - stamp).total_seconds()), 3)
    return None


def _top(levels) -> float | None:
    try:
        return _price(next(iter(levels)).price)
    except StopIteration, AttributeError, TypeError:
        return None


def quote(contract) -> dict | None:
    """{bid, ask, age_s, src} of what the backend already streams for the contract,
    None without a two-sided quote. ``src`` "quote": its market-data line (the
    NBBO); "depth": no such line, but its Level 2 book is open (the order-flow
    algo prices off the book and never asks /market/quote), so the book's top
    level is used. The depth feed covers only some venues, so its touch can be
    wider than the NBBO. ``age_s`` = seconds since the line's last update."""
    ticker = market_data.peek(contract)
    if ticker is not None:
        bid, ask = _price(getattr(ticker, "bid", None)), _price(getattr(ticker, "ask", None))
        if bid is not None and ask is not None and ask >= bid:
            return {"bid": bid, "ask": ask, "age_s": _age(ticker), "src": "quote"}
    book = market_depth.peek(contract)
    if book is not None:
        bid, ask = _top(getattr(book, "domBids", None)), _top(getattr(book, "domAsks", None))
        if bid is not None and ask is not None and ask >= bid:
            return {"bid": bid, "ask": ask, "age_s": _age(book), "src": "depth"}
    return None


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
            key = (int(client_id), int(trade.order.orderId))
            _keep(key, arrival)
            _append(key, arrival)
    return trade


def _keep(key: tuple[int, int], arrival: dict) -> None:
    _arrivals[key] = arrival
    while len(_arrivals) > MAX_KEPT:
        _arrivals.popitem(last=False)


def _path(day) -> Path:
    return DIR / f"{day.isoformat()}.jsonl"


def _append(key: tuple[int, int], arrival: dict) -> None:
    """One line per stamped order; never raises (an order must not fail on a disk error)."""
    row = {
        "client": key[0],
        "order": key[1],
        **arrival,
        "ts": round(datetime.now(UTC).timestamp(), 3),
    }
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        with open(_path(datetime.now(NY).date()), "a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError as e:
        log.warning("arrival quote of order %s not saved: %s", key, e)


def _reload() -> None:
    """Read yesterday's and today's files where they changed since the last read.
    In-memory entries win (they are this process's own, written the same moment)."""
    today = datetime.now(NY).date()
    for day in (today - timedelta(days=1), today):
        path = _path(day)
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            continue
        if _read.get(str(path)) == mtime:
            continue
        _read[str(path)] = mtime
        try:
            with open(path) as f:
                lines = f.readlines()
        except OSError as e:
            log.warning("arrival quotes in %s not read: %s", path, e)
            continue
        for line in lines:
            try:
                r = json.loads(line)
                key = (int(r["client"]), int(r["order"]))
                arrival = {
                    "bid": float(r["bid"]),
                    "ask": float(r["ask"]),
                    "age_s": r.get("age_s"),
                    "src": r.get("src", "quote"),
                }
            except ValueError, KeyError, TypeError:
                continue  # a torn last line from a write in progress
            if key not in _arrivals:
                _keep(key, arrival)


def lookup(client_id, order_id) -> dict | None:
    """The arrival quote of an order, None if unknown."""
    try:
        key = (int(client_id), int(order_id))
    except TypeError, ValueError:
        return None
    if key not in _arrivals:
        _reload()
    return _arrivals.get(key)


def fields(client_id, order_id) -> dict:
    """The execution-row fields: arrivalBid / arrivalAsk / arrivalAgeS / arrivalSource
    ("quote" or "depth"; None = unknown)."""
    a = lookup(client_id, order_id) or {}
    return {
        "arrivalBid": a.get("bid"),
        "arrivalAsk": a.get("ask"),
        "arrivalAgeS": a.get("age_s"),
        "arrivalSource": a.get("src"),
    }


def clear() -> None:
    """Forget what is in memory (the files stay)."""
    _arrivals.clear()
    _read.clear()
