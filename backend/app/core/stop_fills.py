"""Where a stop stood when it filled, and the quote at that moment.

A stop's fill price alone doesn't say what it cost: the slippage is the distance from the
stop level that triggered it, and saved executions carry no order type and no stop price.
So on each live fill of a stock stop-family order this backend placed (STP, STP LMT,
TRAIL, TRAIL LIMIT, or an IB adjustable stop: STP until IB converts it to a trail, FIX PEGGED after), the order's
stop state is kept as TWS last reported it: ib_async refreshes ``orderType``, ``auxPrice``,
``trailStopPrice`` (IB ratchets a trail's stop and sends each move) and the adjustable-stop
fields on ``trade.order`` from every open-order update. With it, the bid / ask the backend
was streaming at that moment, read only (``arrivals.quote``), never requested: None when
nothing streamed the symbol.

Kept per execution (a stop can fill in parts) in memory and appended to
``backtest/data/stopfills/<New York date>.jsonl`` (a recording), read back after a reload
like the arrival quotes. A failure here is logged and never touches the order or the fill.

Slippage of a fill = side x (stop - fill price): positive = filled worse than the stop
(a SELL stop below it, a BUY stop above it). The stop level is TWS's latest report before
the fill; a trail that moved in its last instant may still read its previous level.
"""

import json
import logging
import os
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.core import arrivals
from app.core.ib_numbers import num
from app.core.market_calendar import NY

log = logging.getLogger(__name__)

STOP_TYPES = ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")
# An IB adjustable stop IB converted to a trail: TWS then reports it as FIX PEGGED (12-07); before the
# conversion it is a STP (its adjustedOrderType the target type).
CONVERTED_TYPES = ("FIX PEGGED",)
MAX_KEPT = 20_000
DIR = Path(__file__).resolve().parents[2] / "backtest" / "data" / "stopfills"

_fills: OrderedDict[str, dict] = OrderedDict()
_read: dict[str, float] = {}  # file -> mtime when last read


def is_stop_type(order_type) -> bool:
    """A stop-family order, by the type TWS reports. Not by adjustedOrderType: TWS echoes it as the
    text 'None' on limit and market orders too (and fills in their trailStopPrice: a limit's = its
    limit + $1), so testing its truth read every fill as a stop fill until 12-07."""
    return order_type in STOP_TYPES + CONVERTED_TYPES


def _is_stop(order) -> bool:
    return is_stop_type(order.orderType)


def stop_level(order_type: str | None, aux: float | None, trail_stop: float | None):
    """The price that triggers the order. A plain stop's is its stop price (``auxPrice``).
    A trail's ``auxPrice`` is its trailing amount: the trigger is ``trailStopPrice``, as is
    that of an adjustable stop IB converted to a trail (reported under another type, e.g.
    FIX PEGGED); None when IB sent none."""
    return aux if order_type in ("STP", "STP LMT") else trail_stop


def record(trade, fill) -> dict | None:
    """The row kept for a live fill of a stock stop order, None for any other fill.
    Never raises (``on_exec`` guards it as well)."""
    contract, order = trade.contract, trade.order
    if getattr(contract, "secType", "STK") != "STK" or not _is_stop(order):
        return None
    e = fill.execution
    known = lookup(e.execId)
    if known is not None:
        # IB re-sends executions it already reported (e.g. answering reqExecutions after a reconnect,
        # 12-08 20:36): the quote streaming now isn't the one at the stop. The first row stands.
        return known
    aux, trail_stop = num(order.auxPrice), num(order.trailStopPrice)
    quote = arrivals.quote(contract)
    row = {
        "execId": e.execId,
        "client": order.clientId,
        "order": order.orderId,
        "symbol": contract.symbol,
        "side": e.side,
        "shares": num(e.shares),
        "price": num(e.price),
        "orderType": order.orderType,
        "auxPrice": aux,
        "trailStopPrice": trail_stop,
        "lmtPrice": num(order.lmtPrice),
        "adjustedOrderType": getattr(order, "adjustedOrderType", None) or None,
        "triggerPrice": num(getattr(order, "triggerPrice", None)),
        "stop": stop_level(order.orderType, aux, trail_stop),
        "bid": quote["bid"] if quote else None,
        "ask": quote["ask"] if quote else None,
        "quoteAgeS": quote["age_s"] if quote else None,
        "quoteSource": quote["src"] if quote else None,
        "ts": round(datetime.now(UTC).timestamp(), 3),
    }
    _keep(row)
    _append(row)
    return row


def on_exec(trade, fill) -> None:
    """``ib.execDetailsEvent`` handler (live fills only)."""
    try:
        record(trade, fill)
    except Exception as exc:  # a measurement must never break fill handling
        log.warning("stop fill not recorded: %s", exc)


def _keep(row: dict) -> None:
    _fills[row["execId"]] = row
    while len(_fills) > MAX_KEPT:
        _fills.popitem(last=False)


def _path(day) -> Path:
    return DIR / f"{day.isoformat()}.jsonl"


def _append(row: dict) -> None:
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        with open(_path(datetime.now(NY).date()), "a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError as e:
        log.warning("stop fill %s not saved: %s", row.get("execId"), e)


def _reload() -> None:
    """Yesterday's and today's files where they changed since the last read."""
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
            log.warning("stop fills in %s not read: %s", path, e)
            continue
        for line in lines:
            try:
                row = json.loads(line)
                exec_id = str(row["execId"])
            except ValueError, KeyError, TypeError:
                continue  # a torn last line from a write in progress
            if exec_id not in _fills:
                _fills[exec_id] = row


def lookup(exec_id) -> dict | None:
    if not exec_id:
        return None
    if exec_id not in _fills:
        _reload()
    return _fills.get(exec_id)


FIELDS = ("stopOrderType", "stopPrice", "stopBid", "stopAsk", "stopQuoteAgeS")


def fields(exec_id) -> dict:
    """The execution-row fields: the stop order's type and level at the fill and the bid / ask
    streaming then (all None for a fill that isn't a recorded stop fill)."""
    r = lookup(exec_id) or {}
    if r and not is_stop_type(r.get("orderType")):
        r = {}  # recorded before 12-07's fix, when any fill passed for a stop fill
    return {
        "stopOrderType": r.get("orderType"),
        "stopPrice": r.get("stop"),
        "stopBid": r.get("bid"),
        "stopAsk": r.get("ask"),
        "stopQuoteAgeS": r.get("quoteAgeS"),
    }


def clear() -> None:
    _fills.clear()
    _read.clear()
