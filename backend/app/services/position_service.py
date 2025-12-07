from ib_async import Stock, MarketOrder
from app.core.ib_connection import ib_connection

class PositionService:
    async def get_positions(self):
        ib = ib_connection.get_ib()
        positions = ib.positions()

        position_list = []
        for position in positions:
            position_list.append({
                'account': position.account,
                'symbol': position.contract.symbol,
                'secType': position.contract.secType,
                'position': position.position,
                'avgCost': position.avgCost
            })

        return position_list

    async def close_position(self, symbol: str):
        ib = ib_connection.get_ib()
        positions = ib.positions()

        position_to_close = None
        for position in positions:
            if position.contract.symbol == symbol:
                position_to_close = position
                break

        if not position_to_close:
            raise Exception(f"No position found for symbol: {symbol}")

        quantity = abs(position_to_close.position)
        action = 'SELL' if position_to_close.position > 0 else 'BUY'

        contract = Stock(symbol, 'SMART', 'USD')
        await ib.qualifyContractsAsync(contract)

        order = MarketOrder(action, quantity)
        trade = ib.placeOrder(contract, order)

        return {
            'orderId': trade.order.orderId,
            'symbol': symbol,
            'action': action,
            'quantity': quantity,
            'status': trade.orderStatus.status
        }

    async def close_all_positions(self):
        ib = ib_connection.get_ib()
        positions = ib.positions()

        results = []
        for position in positions:
            symbol = position.contract.symbol
            quantity = abs(position.position)
            action = 'SELL' if position.position > 0 else 'BUY'

            contract = Stock(symbol, 'SMART', 'USD')
            await ib.qualifyContractsAsync(contract)

            order = MarketOrder(action, quantity)
            trade = ib.placeOrder(contract, order)

            results.append({
                'orderId': trade.order.orderId,
                'symbol': symbol,
                'action': action,
                'quantity': quantity,
                'status': trade.orderStatus.status
            })

        return results

position_service = PositionService()
