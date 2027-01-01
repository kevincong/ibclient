"""A bracket's exits must cover what its entry filled. TWS sizes them to the fills as they come in, and
with a fill in parts it can end on a part: SNDK 2026-12-22, 17 bought as 10 + 7, stop left at 10."""

import asyncio
import logging
from copy import copy

from ib_async import OrderStatus

from app.core.ib.ib_connection import ib_connection
from app.core.ib.ib_numbers import qty

log = logging.getLogger(__name__)

SETTLE_S = 1.0  # after the entry's last fill: TWS's own resizing took under 0.1 s


def watch(parent, exits: list) -> None:
    """Once the entry has filled, resize an exit TWS left smaller."""
    parent.filledEvent += lambda _: asyncio.get_running_loop().call_later(
        SETTLE_S, _resize, parent, exits
    )


def _resize(parent, exits: list) -> None:
    if any(qty(t.orderStatus.filled) for t in exits):
        return  # an exit traded: the OCA group reduces the others on purpose
    filled = qty(parent.orderStatus.filled)
    for t in exits:
        gone = t.isDone() or t.orderStatus.status == OrderStatus.PendingCancel
        if gone or qty(t.order.totalQuantity) >= filled:
            continue
        log.warning("%s: exit %s resized to %g", t.contract.symbol, t.order.orderId, filled)
        order = copy(t.order)  # same id: a modification, its other settings stay
        order.totalQuantity = filled
        if t.serverOrder and t.serverOrder.ocaGroup:
            order.ocaGroup = t.serverOrder.ocaGroup  # as TWS renamed it
        ib_connection.order_ib().placeOrder(t.contract, order)
