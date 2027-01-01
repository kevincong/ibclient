"""A bracket's exits cover what its entry filled, also when TWS leaves one at a part of it. No IBKR."""

import asyncio
from types import SimpleNamespace

import pytest
from ib_async import Order, OrderStatus, Stock, Trade

from app.core.ib.ib_connection import ib_connection
from app.services.orders import bracket_exits
from app.services.orders.order_service import order_service

SNDK = Stock("SNDK", "SMART", "USD", conId=5)


class TWS:
    """Takes orders as ib_async does."""

    def __init__(self):
        self.trades, self.modified, self.ids = {}, [], iter(range(100, 200))
        self.client = SimpleNamespace(getReqId=lambda: next(self.ids), clientId=1)

    def placeOrder(self, contract, order):
        if known := self.trades.get(order.orderId):
            self.modified.append(order)
            known.order.totalQuantity = order.totalQuantity
            return known
        status = OrderStatus(orderId=order.orderId, status="PreSubmitted")
        self.trades[order.orderId] = Trade(contract, order, status)
        return self.trades[order.orderId]

    def fill(self, trade, shares, stop_left_at):
        """The entry fills; TWS leaves the attached stop at ``stop_left_at``."""
        trade.orderStatus.status, trade.orderStatus.filled = "Filled", shares
        self.exits()[-1].order.totalQuantity = stop_left_at
        trade.filledEvent.emit(trade)

    def exits(self):
        return list(self.trades.values())[1:]


@pytest.fixture
def desk(monkeypatch):
    monkeypatch.setattr(bracket_exits, "SETTLE_S", 0.01)

    async def stock(symbol, exchange="SMART"):
        return SNDK

    monkeypatch.setattr("app.core.ib.contracts.contracts.stock", stock)

    def install():
        tws = TWS()
        monkeypatch.setattr(ib_connection, "get_ib", lambda: tws)
        return tws

    return install


def enter(tws, then, **kwargs):
    """Place the bracket (17 shares), let ``then(entry, exits)`` happen, wait for the check."""

    async def run():
        await order_service.place_bracket_order(
            "SNDK", "BUY", 17, 85.29, 84.59, oca_type=2, **kwargs
        )
        entry = next(iter(tws.trades.values()))
        then(entry, tws.exits())
        await asyncio.sleep(0.1)

    asyncio.run(run())


def test_a_stop_left_at_the_first_part_of_the_fill_is_resized(desk, caplog):
    """SNDK 2026-12-22: 17 filled as 10 + 7, the stop stayed at 10."""
    tws = desk()

    def then(entry, exits):
        exits[0].serverOrder = Order(ocaGroup="856641710")  # TWS's own name for the group
        tws.fill(entry, 17, stop_left_at=10)

    enter(tws, then, stop_adjust_trigger_price=85.47, stop_adjust_stop_price=85.44)
    (sent,) = tws.modified
    stop = tws.exits()[0].order
    assert (sent.orderId, sent.totalQuantity, float(sent.auxPrice)) == (stop.orderId, 17, 84.59)
    assert (sent.ocaGroup, float(sent.triggerPrice), sent.parentId) == ("856641710", 85.47, 100)
    assert "resized to 17" in caplog.text


def test_a_stop_of_the_right_size_is_left_alone(desk):
    tws = desk()
    enter(tws, lambda entry, exits: tws.fill(entry, 17, stop_left_at=17))
    assert tws.modified == []


@pytest.mark.parametrize("status", ["Cancelled", "PendingCancel", "Filled"])
def test_a_stop_already_gone_is_not_sent_again(desk, status):
    """The algo replaced it meanwhile: a second one would sell twice."""
    tws = desk()

    def then(entry, exits):
        tws.fill(entry, 17, stop_left_at=10)
        exits[0].orderStatus.status = status

    enter(tws, then)
    assert tws.modified == []


def test_exits_reduced_by_a_take_profit_are_left_alone(desk):
    """An OCA group of type 2 shrinks the stop by what the take-profit sold."""
    tws = desk()

    def then(entry, exits):
        exits[0].orderStatus.filled = 7
        tws.fill(entry, 17, stop_left_at=10)

    enter(tws, then, take_profit_price=90.0)
    assert tws.modified == []


@pytest.mark.parametrize("group", ["", "TWS-7"])
def test_a_resized_exit_keeps_the_group_as_tws_named_it(desk, group):
    """TWS renames a bracket's group; sent back under the old name the stop would leave it."""
    tws = desk()

    def then(entry, exits):
        ours = exits[0].order.ocaGroup
        exits[0].serverOrder = Order(ocaGroup=group)
        tws.fill(entry, 17, stop_left_at=10)
        tws.expected = group or ours

    enter(tws, then)
    (sent,) = tws.modified
    assert sent.totalQuantity == 17 and sent.ocaGroup == tws.expected
