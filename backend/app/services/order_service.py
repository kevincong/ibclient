from ib_async import Stock, Order, MarketOrder, LimitOrder, StopOrder
from app.core.ib_connection import ib_connection

class OrderService:
    async def place_market_order(self, symbol: str, action: str, quantity: int):
        ib = ib_connection.get_ib()

        contract = Stock(symbol, 'SMART', 'USD')
        await ib.qualifyContractsAsync(contract)

        order = MarketOrder(action, quantity)
        trade = ib.placeOrder(contract, order)

        return {
            'orderId': trade.order.orderId,
            'symbol': symbol,
            'action': action,
            'quantity': quantity,
            'orderType': 'MARKET',
            'status': trade.orderStatus.status
        }

    async def place_limit_order(self, symbol: str, action: str, quantity: int, limit_price: float):
        ib = ib_connection.get_ib()

        contract = Stock(symbol, 'SMART', 'USD')
        await ib.qualifyContractsAsync(contract)

        order = LimitOrder(action, quantity, limit_price)
        trade = ib.placeOrder(contract, order)

        return {
            'orderId': trade.order.orderId,
            'symbol': symbol,
            'action': action,
            'quantity': quantity,
            'orderType': 'LIMIT',
            'limitPrice': limit_price,
            'status': trade.orderStatus.status
        }

    async def place_stop_order(self, symbol: str, action: str, quantity: int, stop_price: float):
        ib = ib_connection.get_ib()

        contract = Stock(symbol, 'SMART', 'USD')
        await ib.qualifyContractsAsync(contract)

        order = StopOrder(action, quantity, stop_price)
        trade = ib.placeOrder(contract, order)

        return {
            'orderId': trade.order.orderId,
            'symbol': symbol,
            'action': action,
            'quantity': quantity,
            'orderType': 'STOP',
            'stopPrice': stop_price,
            'status': trade.orderStatus.status
        }

    async def place_trailing_stop_order(self, symbol: str, action: str, quantity: int, trailing_percent: float):
        ib = ib_connection.get_ib()

        contract = Stock(symbol, 'SMART', 'USD')
        await ib.qualifyContractsAsync(contract)

        order = Order()
        order.action = action
        order.totalQuantity = quantity
        order.orderType = 'TRAIL'
        order.trailingPercent = trailing_percent

        trade = ib.placeOrder(contract, order)

        return {
            'orderId': trade.order.orderId,
            'symbol': symbol,
            'action': action,
            'quantity': quantity,
            'orderType': 'TRAIL',
            'trailingPercent': trailing_percent,
            'status': trade.orderStatus.status
        }

order_service = OrderService()
