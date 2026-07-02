from datetime import datetime, time
from zoneinfo import ZoneInfo

from ib_async import Stock, MarketOrder, LimitOrder
from app.core.ib_connection import ib_connection
from app.services.order_service import order_service

# Marketable-limit buffer used to cross the spread when closing outside RTH,
# where plain market orders are not accepted.
EXT_HOURS_SLIPPAGE_PCT = 0.005

# Regular US trading hours, used to decide market vs. marketable-limit closing.
NY = ZoneInfo("America/New_York")
RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)


def _is_extended_hours() -> bool:
    """True when the current NY time is outside regular trading hours, where
    plain market orders are rejected and a marketable limit is required."""
    now = datetime.now(NY)
    if now.weekday() >= 5:
        return True
    return not (RTH_OPEN <= now.time() <= RTH_CLOSE)


class PositionService:
    async def get_positions(self):
        ib = ib_connection.get_ib()
        portfolio = ib.portfolio()

        position_list = []
        for item in portfolio:
            position_list.append({
                'account': item.account,
                'symbol': item.contract.symbol,
                'secType': item.contract.secType,
                'position': item.position,
                'avgCost': item.averageCost,
                'marketPrice': item.marketPrice,
                'marketValue': item.marketValue,
                'unrealizedPNL': item.unrealizedPNL,
                'realizedPNL': item.realizedPNL
            })

        return position_list

    async def close_position(self, symbol: str):
        ib = ib_connection.get_ib()

        position_to_close = next(
            (p for p in ib.positions() if p.contract.symbol == symbol), None
        )
        if not position_to_close:
            raise Exception(f"No position found for symbol: {symbol}")

        quantity = abs(position_to_close.position)
        action = 'SELL' if position_to_close.position > 0 else 'BUY'

        contract = Stock(symbol, 'SMART', 'USD')
        await ib.qualifyContractsAsync(contract)

        # Same market-vs-marketable-limit decision as close_all_positions:
        # outside RTH a plain market order would be rejected.
        order, order_type, limit_price = await self._build_close_order(
            symbol, action, quantity, _is_extended_hours()
        )
        trade = ib.placeOrder(contract, order)

        return {
            'orderId': trade.order.orderId,
            'symbol': symbol,
            'action': action,
            'quantity': quantity,
            'orderType': order_type,
            'limitPrice': limit_price,
            'status': trade.orderStatus.status
        }

    async def _build_close_order(self, symbol: str, action: str, quantity: int,
                                 extended_hours: bool):
        """Build the order used to flatten a position. In RTH a plain market
        order; outside RTH a marketable limit (crossing the spread) with
        ``outsideRth`` set, since market orders are rejected in extended hours."""
        if not extended_hours:
            return MarketOrder(action, quantity), 'MARKET', None

        price = await order_service.get_stock_price(symbol)
        if action == 'SELL':
            limit_price = round(price * (1 - EXT_HOURS_SLIPPAGE_PCT), 2)
        else:
            limit_price = round(price * (1 + EXT_HOURS_SLIPPAGE_PCT), 2)
        order = LimitOrder(action, quantity, limit_price)
        order.outsideRth = True
        return order, 'LIMIT', limit_price

    async def close_all_positions(self):
        ib = ib_connection.get_ib()
        positions = ib.positions()

        # Outside RTH, market orders are rejected; close with marketable limits.
        extended_hours = _is_extended_hours()

        results = []
        for position in positions:
            symbol = position.contract.symbol
            quantity = abs(position.position)
            action = 'SELL' if position.position > 0 else 'BUY'

            contract = Stock(symbol, 'SMART', 'USD')
            await ib.qualifyContractsAsync(contract)

            order, order_type, limit_price = await self._build_close_order(
                symbol, action, quantity, extended_hours
            )
            trade = ib.placeOrder(contract, order)

            results.append({
                'orderId': trade.order.orderId,
                'symbol': symbol,
                'action': action,
                'quantity': quantity,
                'orderType': order_type,
                'limitPrice': limit_price,
                'status': trade.orderStatus.status
            })

        return results

position_service = PositionService()
