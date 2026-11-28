"""trade_info reports an order's IB adjustable-stop fields."""

from ib_async import Order, OrderStatus, Stock, Trade

from app.services.order_service import trade_info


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
