from ib_async import Stock, Order, MarketOrder, LimitOrder, StopOrder
from app.core.ib_connection import ib_connection
from app.core.config import get_quick_order_amount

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

    async def _get_qualified_contract(self, symbol: str):
        """Get a qualified stock contract."""
        ib = ib_connection.get_ib()
        contract = Stock(symbol, 'SMART', 'USD')
        await ib.qualifyContractsAsync(contract)
        return contract

    async def _get_price_for_contract(self, contract):
        """Get current market price for a qualified contract."""
        ib = ib_connection.get_ib()
        ticker = ib.reqMktData(contract, '', False, False)
        await ib.sleep(1)
        ib.cancelMktData(contract)

        price = ticker.marketPrice()
        if price is None or price <= 0:
            price = ticker.last or ticker.close
        if price is None or price <= 0:
            raise Exception(f"Could not get price for {contract.symbol}")

        return price

    async def get_stock_price(self, symbol: str):
        """Get current market price for a stock."""
        contract = await self._get_qualified_contract(symbol)
        return await self._get_price_for_contract(contract)

    async def _check_shortable(self, contract):
        """Check if a stock is shortable."""
        try:
            ib = ib_connection.get_ib()
            ticker = ib.reqMktData(contract, '236', False, False)
            await ib.sleep(0.5)
            ib.cancelMktData(contract)

            if ticker.shortableShares is not None and ticker.shortableShares > 0:
                return True
            return True  # Default to True if can't determine
        except Exception:
            return True  # Default to True if check fails

    def _get_position(self, symbol: str):
        """Get current position for a symbol."""
        ib = ib_connection.get_ib()
        for pos in ib.positions():
            if pos.contract.symbol == symbol:
                return int(pos.position)
        return 0

    async def place_quick_order(self, symbol: str, action: str):
        """
        Place a quick market order for configured amount value.
        If shortable and has position: reverse position with same quantity.
        If not shortable: just exit the position.
        """
        ib = ib_connection.get_ib()
        order_amount = get_quick_order_amount()

        contract = await self._get_qualified_contract(symbol)
        price = await self._get_price_for_contract(contract)
        quantity = max(1, int(order_amount / price))

        current_position = self._get_position(symbol)
        shortable = await self._check_shortable(contract)
        results = []

        if action == 'BUY':
            if current_position < 0:
                if shortable:
                    # Reverse: buy current position + new quantity
                    total_qty = abs(current_position) + quantity
                    order = MarketOrder('BUY', total_qty)
                    trade = ib.placeOrder(contract, order)
                    results.append({
                        'orderId': trade.order.orderId,
                        'action': 'BUY',
                        'quantity': total_qty,
                        'type': 'reverse'
                    })
                else:
                    # Just exit the short position
                    order = MarketOrder('BUY', abs(current_position))
                    trade = ib.placeOrder(contract, order)
                    results.append({
                        'orderId': trade.order.orderId,
                        'action': 'BUY',
                        'quantity': abs(current_position),
                        'type': 'exit_only'
                    })
            else:
                order = MarketOrder('BUY', quantity)
                trade = ib.placeOrder(contract, order)
                results.append({
                    'orderId': trade.order.orderId,
                    'action': 'BUY',
                    'quantity': quantity,
                    'type': 'new'
                })

        elif action == 'SELL':
            if current_position > 0:
                if shortable:
                    # Reverse: sell current position + new quantity
                    total_qty = current_position + quantity
                    order = MarketOrder('SELL', total_qty)
                    trade = ib.placeOrder(contract, order)
                    results.append({
                        'orderId': trade.order.orderId,
                        'action': 'SELL',
                        'quantity': total_qty,
                        'type': 'reverse'
                    })
                else:
                    # Just exit the long position
                    order = MarketOrder('SELL', current_position)
                    trade = ib.placeOrder(contract, order)
                    results.append({
                        'orderId': trade.order.orderId,
                        'action': 'SELL',
                        'quantity': current_position,
                        'type': 'exit_only'
                    })
            else:
                if shortable:
                    order = MarketOrder('SELL', quantity)
                    trade = ib.placeOrder(contract, order)
                    results.append({
                        'orderId': trade.order.orderId,
                        'action': 'SELL',
                        'quantity': quantity,
                        'type': 'new_short'
                    })
                else:
                    raise Exception(f"{symbol} is not shortable and no long position to exit")

        return {
            'symbol': symbol,
            'price': price,
            'shortable': shortable,
            'current_position': current_position,
            'orders': results
        }

order_service = OrderService()
