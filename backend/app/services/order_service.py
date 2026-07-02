import asyncio
from typing import Optional

from ib_async import Stock, Order, MarketOrder, LimitOrder, StopOrder
from app.core.ib_connection import ib_connection
from app.core.config import get_quick_order_amount


class OrderService:
    # --- shared helpers ---

    async def _get_qualified_contract(self, symbol: str, exchange: str = 'SMART'):
        """Qualified stock contract routed to ``exchange``.

        qualifyContracts resets the exchange to the primary listing, so the
        requested route (e.g. OVERNIGHT) is re-applied after qualification.
        """
        ib = ib_connection.get_ib()
        contract = Stock(symbol, exchange, 'USD')
        await ib.qualifyContractsAsync(contract)
        contract.exchange = exchange
        return contract

    @staticmethod
    def _order_result(trade, **extra) -> dict:
        """Common response fields for a just-placed order."""
        return {
            'orderId': trade.order.orderId,
            'symbol': trade.contract.symbol,
            'action': trade.order.action,
            'quantity': int(trade.order.totalQuantity),
            'status': trade.orderStatus.status,
            **extra,
        }

    # --- order placement ---

    async def place_market_order(self, symbol: str, action: str, quantity: int):
        ib = ib_connection.get_ib()
        contract = await self._get_qualified_contract(symbol)
        trade = ib.placeOrder(contract, MarketOrder(action, quantity))
        return self._order_result(trade, orderType='MARKET')

    async def place_limit_order(self, symbol: str, action: str, quantity: int, limit_price: float,
                                outside_rth: bool = False, tif: str = 'DAY',
                                exchange: str = 'SMART', wait_fill: bool = False):
        ib = ib_connection.get_ib()
        contract = await self._get_qualified_contract(symbol, exchange)

        order = LimitOrder(action, quantity, limit_price)
        order.outsideRth = outside_rth
        order.tif = tif
        trade = ib.placeOrder(contract, order)

        if wait_fill:
            for _ in range(40):  # wait up to ~20s for a terminal state
                await asyncio.sleep(0.5)
                if trade.orderStatus.status in ('Filled', 'Cancelled', 'ApiCancelled'):
                    break

        return self._order_result(
            trade,
            orderType='LIMIT',
            limitPrice=limit_price,
            outsideRth=outside_rth,
            tif=tif,
            exchange=exchange,
            filled=int(trade.orderStatus.filled or 0),
            avgFillPrice=float(trade.orderStatus.avgFillPrice or 0.0),
        )

    async def place_stop_order(self, symbol: str, action: str, quantity: int, stop_price: float):
        ib = ib_connection.get_ib()
        contract = await self._get_qualified_contract(symbol)
        trade = ib.placeOrder(contract, StopOrder(action, quantity, stop_price))
        return self._order_result(trade, orderType='STOP', stopPrice=stop_price)

    async def place_trailing_stop_order(self, symbol: str, action: str, quantity: int,
                                        trailing_percent: float, stop_price: Optional[float] = None):
        ib = ib_connection.get_ib()
        contract = await self._get_qualified_contract(symbol)

        order = Order()
        order.action = action
        order.totalQuantity = quantity
        order.orderType = 'TRAIL'
        order.trailingPercent = trailing_percent
        # Optional fixed stop price: the trail starts here and only ratchets up.
        if stop_price is not None:
            order.trailStopPrice = stop_price

        trade = ib.placeOrder(contract, order)
        return self._order_result(
            trade, orderType='TRAIL', trailingPercent=trailing_percent, trailStopPrice=stop_price
        )

    # --- order tracking ---

    async def get_open_orders(self):
        """List live (open) orders so external clients can track/cancel them."""
        ib = ib_connection.get_ib()
        try:
            await ib.reqAllOpenOrdersAsync()
        except Exception:
            pass
        return [
            {
                'orderId': t.order.orderId,
                'symbol': t.contract.symbol,
                'action': t.order.action,
                'orderType': t.order.orderType,
                'quantity': t.order.totalQuantity,
                'status': t.orderStatus.status,
                'avgFillPrice': float(t.orderStatus.avgFillPrice or 0.0),
            }
            for t in ib.openTrades()
        ]

    async def cancel_order(self, order_id: int):
        """Cancel a live order by its orderId."""
        ib = ib_connection.get_ib()
        try:
            await ib.reqAllOpenOrdersAsync()
        except Exception:
            pass
        for t in ib.openTrades():
            if t.order.orderId == order_id:
                ib.cancelOrder(t.order)
                return {'orderId': order_id, 'cancelled': True}
        return {'orderId': order_id, 'cancelled': False, 'reason': 'not found in open orders'}

    # --- market data ---

    @staticmethod
    def _valid_price(value) -> bool:
        # Reject None, non-positive, and NaN (nan != nan).
        return value is not None and value == value and value > 0

    async def _get_price_for_contract(self, contract):
        """Get current market price for a qualified contract."""
        ib = ib_connection.get_ib()
        ticker = ib.reqMktData(contract, '', False, False)
        await asyncio.sleep(1.5)
        ib.cancelMktData(contract)

        for candidate in (ticker.marketPrice(), ticker.last, ticker.close):
            if self._valid_price(candidate):
                return float(candidate)

        raise Exception(f"Could not get price for {contract.symbol}")

    async def get_stock_price(self, symbol: str):
        """Get current market price for a stock."""
        contract = await self._get_qualified_contract(symbol)
        return await self._get_price_for_contract(contract)

    async def _check_shortable(self, contract) -> bool:
        """Whether a stock can be sold short, defaulting to True when unknown.

        Generic tick 236 reports shortable share counts; only an explicit
        "no shares available" answer counts as not shortable.
        """
        try:
            ib = ib_connection.get_ib()
            ticker = ib.reqMktData(contract, '236', False, False)
            await asyncio.sleep(0.5)
            ib.cancelMktData(contract)
            if ticker.shortableShares is not None and ticker.shortableShares <= 0:
                return False
            return True
        except Exception:
            return True  # Default to True if check fails

    def _get_position(self, symbol: str):
        """Get current position for a symbol."""
        ib = ib_connection.get_ib()
        for pos in ib.positions():
            if pos.contract.symbol == symbol:
                return int(pos.position)
        return 0

    # --- quick orders ---

    async def place_quick_order(self, symbol: str, action: str):
        """
        Place a quick market order for the configured dollar amount.

        If the order opposes an existing position: reverse it (exit + re-enter
        the other way) when the stock is shortable, otherwise just exit.
        SELL with no position opens a new short (shortable stocks only).
        """
        ib = ib_connection.get_ib()
        order_amount = get_quick_order_amount()

        contract = await self._get_qualified_contract(symbol)
        price = await self._get_price_for_contract(contract)
        quantity = max(1, int(order_amount / price))

        current_position = self._get_position(symbol)
        shortable = await self._check_shortable(contract)

        # position sign this order trades against (BUY opposes shorts, SELL longs)
        opposing = -current_position if action == 'BUY' else current_position

        if opposing > 0:
            if shortable:
                order_qty, order_kind = opposing + quantity, 'reverse'
            else:
                order_qty, order_kind = opposing, 'exit_only'
        elif action == 'SELL' and current_position <= 0 and not shortable:
            raise Exception(f"{symbol} is not shortable and no long position to exit")
        else:
            order_qty = quantity
            order_kind = 'new_short' if (action == 'SELL' and current_position <= 0) else 'new'

        trade = ib.placeOrder(contract, MarketOrder(action, order_qty))
        return {
            'symbol': symbol,
            'price': price,
            'shortable': shortable,
            'current_position': current_position,
            'orders': [{
                'orderId': trade.order.orderId,
                'action': action,
                'quantity': order_qty,
                'type': order_kind,
            }],
        }


order_service = OrderService()
