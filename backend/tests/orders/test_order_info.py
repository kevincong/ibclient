"""trade_info: an order's IB adjustable-stop fields, and its fills after a reconnect."""

from decimal import Decimal

import pytest
from ib_async import IB, Contract, Execution, Order, OrderState, OrderStatus, Stock, Trade

from app.services.orders.order_service import trade_info


def _trade(order: Order) -> Trade:
    return Trade(Stock("AAPL"), order, OrderStatus(orderId=7, status="PreSubmitted"), [], [])


def test_adjustable_stop_fields_are_reported():
    o = Order(orderId=7, action="SELL", orderType="STP", totalQuantity=5, auxPrice=99.0)
    o.triggerPrice, o.adjustedOrderType, o.adjustedTrailingAmount = 101.5, "TRAIL", 1.25
    o.adjustedStopPrice = 100.0
    info = trade_info(_trade(o))
    assert info["triggerPrice"] == 101.5 and info["adjustedOrderType"] == "TRAIL"
    assert info["adjustedStopPrice"] == 100.0 and info["adjustedTrailingAmount"] == 1.25


def test_a_plain_order_has_them_unset():
    info = trade_info(_trade(Order(orderId=8, action="BUY", orderType="LMT", totalQuantity=1)))
    assert info["triggerPrice"] is None and info["adjustedOrderType"] is None
    assert info["adjustedStopPrice"] is None and info["adjustedTrailingAmount"] is None


STOCK = Stock("USAR", "SMART", "USD", conId=1)


def _relisted(contract, total, filled, status, text, fills=()):
    """A finished order's row after a reconnect: ib_async's own handlers, fed what TWS sent on
    2026-12-23 (no orderStatus message)."""
    ib = IB()
    order = Order(orderId=7, permId=99, clientId=1, action="SELL", totalQuantity=Decimal(total))
    order.filledQuantity = Decimal(filled)
    ib.wrapper.completedOrder(contract, order, OrderState(status=status, completedStatus=text))
    for n, (traded, shares, price) in enumerate(fills):
        done = Execution(execId=str(n), orderId=7, permId=99, clientId=1)
        done.shares, done.price = Decimal(shares), price
        ib.wrapper.execDetails(-1, traded, done)
    row = trade_info(ib.trades()[0])
    return [row[k] for k in ("status", "quantity", "filled", "remaining", "avgFillPrice")]


def test_a_filled_order_keeps_its_fills_after_a_reconnect():
    fills = [(STOCK, 174, 5.98), (STOCK, 50, 6.00)]
    row = _relisted(STOCK, 0, 224, "Filled", "Filled Size: 224", fills)
    assert row == ["Filled", 224, 224, 0, pytest.approx((174 * 5.98 + 50 * 6.00) / 224)]


@pytest.mark.parametrize(("filled", "fills"), [(0, ()), (3, [(STOCK, 3, 5.98)])])
def test_a_cancelled_order_says_what_it_filled_after_a_reconnect(filled, fills):
    row = _relisted(STOCK, 8, filled, "Cancelled", "Cancelled by Trader", fills)
    assert row == ["Cancelled", 8, filled, 8 - filled, 5.98 if filled else 0]


def test_a_combos_price_leaves_its_legs_out():
    combo, leg = Contract(symbol="SPY", secType="BAG"), Contract(symbol="SPY", secType="OPT")
    fills = [(leg, 2, 4.10), (combo, 2, 1.25), (leg, 2, 2.85)]
    row = _relisted(combo, 0, 2, "Filled", "Filled Size: 2", fills)
    assert row == ["Filled", 2, 2, 0, 1.25]


def test_a_working_orders_own_report_counts():
    order = Order(orderId=7, totalQuantity=10)
    report = OrderStatus(orderId=7, status="Submitted", filled=4, remaining=6, avgFillPrice=5.0)
    row = trade_info(Trade(STOCK, order, report, [], []))
    assert [row[k] for k in ("quantity", "filled", "remaining", "avgFillPrice")] == [10, 4, 6, 5.0]
