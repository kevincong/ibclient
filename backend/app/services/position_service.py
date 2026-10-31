from copy import copy

from ib_async import MarketOrder, LimitOrder

from app.core import market_calendar
from app.core.errors import MarketDataError, NotFoundError
from app.core.ib_connection import ib_connection
from app.services.market_service import market_service

# Marketable-limit buffer past the touch (bid for sells, ask for buys) used to
# cross the spread when closing outside RTH, where market orders are rejected.
EXT_HOURS_SLIPPAGE_PCT = 0.005

# IBKR's overnight venue (20:00-04:00 ET); requires overnight trading permission.
OVERNIGHT_VENUE = 'OVERNIGHT'


def _current_session() -> str:
    return market_calendar.session(market_calendar.now_ny())


def portfolio_items() -> list[dict]:
    """Portfolio rows with market value and P&L (shared by /positions and
    /account/portfolio)."""
    ib = ib_connection.get_ib()
    return [
        {
            'account': item.account,
            'symbol': item.contract.symbol,
            'secType': item.contract.secType,
            'position': item.position,
            'avgCost': item.averageCost,
            'marketPrice': item.marketPrice,
            'marketValue': item.marketValue,
            'unrealizedPNL': item.unrealizedPNL,
            'realizedPNL': item.realizedPNL,
        }
        for item in ib.portfolio()
    ]


class PositionService:
    async def get_positions(self):
        return portfolio_items()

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
            raise NotFoundError(f"No stock position found for symbol: {symbol}")
        return await self._close(position, _current_session())

    async def _close(self, position, session: str) -> dict:
        """Flatten one position using its own contract (exact conId) in the
        account that holds it."""
        ib = ib_connection.get_ib()
        symbol = position.contract.symbol
        quantity = abs(position.position)
        action = 'SELL' if position.position > 0 else 'BUY'

        # Position contracts arrive without a routable exchange; copy so the
        # ib_async-owned object isn't mutated.
        contract = copy(position.contract)
        contract.exchange = OVERNIGHT_VENUE if session == 'OVERNIGHT' else 'SMART'

        order, order_type, limit_price = await self._build_close_order(
            contract, action, quantity, session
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
            'exchange': contract.exchange,
            'status': trade.orderStatus.status
        }

    async def _build_close_order(self, contract, action: str, quantity: float, session: str):
        """Build the order used to flatten a position.

        RTH: a plain market order. Otherwise (extended, overnight, or closed —
        where it queues for the next session) a marketable limit priced off
        the touch with ``outsideRth`` set, since market orders are rejected
        outside RTH.
        """
        if session == 'RTH':
            return MarketOrder(action, quantity), 'MARKET', None

        quote = await market_service.get_contract_quote(contract)
        if action == 'SELL':
            ref = quote['bid'] or quote['last']
            factor = 1 - EXT_HOURS_SLIPPAGE_PCT
        else:
            ref = quote['ask'] or quote['last']
            factor = 1 + EXT_HOURS_SLIPPAGE_PCT
        if not ref:
            raise MarketDataError(f"No quote to price the closing order for {contract.symbol}")
        limit_price = round(ref * factor, 2)
        order = LimitOrder(action, quantity, limit_price)
        order.outsideRth = True
        return order, 'LIMIT', limit_price

    async def close_all_positions(self):
        """Close every stock position. Each symbol is attempted independently:
        one failure (e.g. no price outside RTH) must not leave the remaining
        positions open. Failures are reported per symbol with status 'Error'."""
        session = _current_session()

        results = []
        for position in self._stock_positions():
            try:
                results.append(await self._close(position, session))
            except Exception as e:
                results.append({
                    'symbol': position.contract.symbol,
                    'status': 'Error',
                    'error': str(e),
                })

        return results


position_service = PositionService()
