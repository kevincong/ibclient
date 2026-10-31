from copy import copy
from datetime import datetime, time
from zoneinfo import ZoneInfo

from ib_async import MarketOrder, LimitOrder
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

    @staticmethod
    def _stock_positions():
        """Open stock positions. Close endpoints are symbol-addressed and priced
        as stock, so options/futures sharing an underlying's symbol must never
        be matched (closing them as ``Stock(symbol)`` would trade the wrong
        instrument and open a naked stock position)."""
        ib = ib_connection.get_ib()
        return [p for p in ib.positions() if p.contract.secType == 'STK' and p.position]

    async def close_position(self, symbol: str):
        position = next(
            (p for p in self._stock_positions() if p.contract.symbol == symbol), None
        )
        if not position:
            raise Exception(f"No stock position found for symbol: {symbol}")

        # Same market-vs-marketable-limit decision as close_all_positions:
        # outside RTH a plain market order would be rejected.
        return await self._close(position, _is_extended_hours())

    async def _close(self, position, extended_hours: bool) -> dict:
        """Flatten one position using its own contract (exact conId) in the
        account that holds it."""
        ib = ib_connection.get_ib()
        symbol = position.contract.symbol
        quantity = abs(position.position)
        action = 'SELL' if position.position > 0 else 'BUY'

        # Position contracts arrive without a routable exchange; copy so the
        # ib_async-owned object isn't mutated.
        contract = copy(position.contract)
        contract.exchange = 'SMART'

        order, order_type, limit_price = await self._build_close_order(
            contract, action, quantity, extended_hours
        )
        order.account = position.account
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

    async def _build_close_order(self, contract, action: str, quantity: float,
                                 extended_hours: bool):
        """Build the order used to flatten a position. In RTH a plain market
        order; outside RTH a marketable limit (crossing the spread) with
        ``outsideRth`` set, since market orders are rejected in extended hours."""
        if not extended_hours:
            return MarketOrder(action, quantity), 'MARKET', None

        price = await order_service.get_contract_price(contract)
        if action == 'SELL':
            limit_price = round(price * (1 - EXT_HOURS_SLIPPAGE_PCT), 2)
        else:
            limit_price = round(price * (1 + EXT_HOURS_SLIPPAGE_PCT), 2)
        order = LimitOrder(action, quantity, limit_price)
        order.outsideRth = True
        return order, 'LIMIT', limit_price

    async def close_all_positions(self):
        """Close every stock position. Each symbol is attempted independently:
        one failure (e.g. no price outside RTH) must not leave the remaining
        positions open. Failures are reported per symbol with status 'Error'."""
        # Outside RTH, market orders are rejected; close with marketable limits.
        extended_hours = _is_extended_hours()

        results = []
        for position in self._stock_positions():
            try:
                results.append(await self._close(position, extended_hours))
            except Exception as e:
                results.append({
                    'symbol': position.contract.symbol,
                    'status': 'Error',
                    'error': str(e),
                })

        return results

position_service = PositionService()
