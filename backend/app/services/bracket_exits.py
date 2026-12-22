"""A bracket's exits must cover what its entry filled. TWS sizes attached orders to the entry's fills
as they come in, and with a fill in parts the updates can cross: SNDK 2026-12-22, 17 bought as 10 + 7,
the stop went 10, 17, then back to 10 a millisecond later and stayed there, so 7 shares had no stop
for 37 minutes. So a moment after the entry has filled, an exit left smaller is sent again at the full
size (a modification: same order, same OCA group and adjustable-stop fields)."""

import asyncio
import logging
from copy import copy

from ib_async import OrderStatus

from app.core.ib_connection import ib_connection
from app.core.ib_numbers import qty

log = logging.getLogger(__name__)

SETTLE_S = 1.0  # after the entry's last fill: TWS's own resizing took under 0.1 s
CHECKS = 3  # the check runs again after each correction
_tasks: set[asyncio.Task] = set()


def short_exits(parent, exits: list) -> list:
    """The working exits smaller than the filled entry. None once any exit has traded: an OCA group
    then reduces the others on purpose."""
    filled = qty(parent.orderStatus.filled)
    if not filled or any(qty(t.orderStatus.filled) for t in exits):
        return []
    return [
        t
        for t in exits
        if not t.isDone()
        and t.orderStatus.status != OrderStatus.PendingCancel
        and qty(t.order.totalQuantity) < filled
    ]


def resize(ib, trade, shares: float) -> None:
    order = copy(trade.order)
    order.totalQuantity = shares
    if trade.serverOrder and trade.serverOrder.ocaGroup:
        order.ocaGroup = trade.serverOrder.ocaGroup  # TWS renamed it; IB refuses to change it
    ib.placeOrder(trade.contract, order)


async def _check(parent, exits: list) -> None:
    for _ in range(CHECKS):
        await asyncio.sleep(SETTLE_S)
        short = short_exits(parent, exits)
        if not short:
            return
        shares = qty(parent.orderStatus.filled)
        for trade in short:
            log.warning(
                "%s: exit %s covers %g of the %g shares its entry filled; resizing it",
                trade.contract.symbol,
                trade.order.orderId,
                qty(trade.order.totalQuantity),
                shares,
            )
            resize(ib_connection.order_ib(), trade, shares)
    await asyncio.sleep(SETTLE_S)
    for trade in short_exits(parent, exits):
        log.error("%s: exit %s is still too small", trade.contract.symbol, trade.order.orderId)


async def _guarded(parent, exits: list) -> None:
    try:
        await _check(parent, exits)
    except Exception as e:  # a background check: nothing awaits it
        log.warning("bracket exits of order %s unchecked: %s", parent.order.orderId, e)


def watch(parent, exits: list) -> None:
    """Check ``exits`` once the entry has filled (whenever that is, while this backend runs)."""

    def on_filled(*_) -> None:
        task = asyncio.get_running_loop().create_task(_guarded(parent, exits))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

    parent.filledEvent += on_filled
