import asyncio
from typing import Optional

from ib_async import Stock, Order, MarketOrder, LimitOrder, StopOrder
from app.core.ib_connection import ib_connection
from app.core.config import get_quick_order_amount

# Snapshot fields arrive asynchronously after reqMktData; instead of a fixed
# worst-case sleep, poll and return as soon as the data lands (typically a few
# hundred ms) with the old fixed delay as the timeout ceiling.
SNAPSHOT_TIMEOUT = 1.5
SNAPSHOT_POLL = 0.1
WAIT_FILL_TIMEOUT = 20.0
WAIT_FILL_POLL = 0.15


class OrderService:
    def __init__(self):
        # Qualification is an IB round-trip on every price/quote/order call;
        # a symbol's conId doesn't change intraday, so cache per route.
        self._contract_cache: dict[tuple, object] = {}

    # --- shared helpers ---

    async def get_qualified_contract(self, symbol: str, exchange: str = 'SMART'):
        """Qualified stock contract routed to ``exchange``, cached per route.

        qualifyContracts resets the exchange to the primary listing, so the
        requested route (e.g. OVERNIGHT) is re-applied after qualification.
        """
        key = (symbol, exchange)
        cached = self._contract_cache.get(key)
        if cached is not None:
            return cached

        ib = ib_connection.get_ib()
        contract = Stock(symbol, exchange, 'USD')
        await ib.qualifyContractsAsync(contract)
        contract.exchange = exchange
        if contract.conId:  # only cache successful qualifications
            self._contract_cache[key] = contract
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
        contract = await self.get_qualified_contract(symbol)
        trade = ib.placeOrder(contract, MarketOrder(action, quantity))
        return self._order_result(trade, orderType='MARKET')

    async def place_limit_order(self, symbol: str, action: str, quantity: int, limit_price: float,
                                outside_rth: bool = False, tif: str = 'DAY',
                                exchange: str = 'SMART', wait_fill: bool = False):
        ib = ib_connection.get_ib()
        contract = await self.get_qualified_contract(symbol, exchange)

        order = LimitOrder(action, quantity, limit_price)
        order.outsideRth = outside_rth
        order.tif = tif
        trade = ib.placeOrder(contract, order)

        if wait_fill:
            # Marketable limits usually fill in well under a second; a tight
            # poll returns the moment the order reaches a terminal state.
            # isDone() includes 'Inactive' (IB's status for a rejected order),
            # so a rejection returns immediately instead of after the timeout.
            deadline = asyncio.get_event_loop().time() + WAIT_FILL_TIMEOUT
            while asyncio.get_event_loop().time() < deadline:
                if trade.isDone():
                    break
                await asyncio.sleep(WAIT_FILL_POLL)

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
        contract = await self.get_qualified_contract(symbol)
        trade = ib.placeOrder(contract, StopOrder(action, quantity, stop_price))
        return self._order_result(trade, orderType='STOP', stopPrice=stop_price)

    async def place_trailing_stop_order(self, symbol: str, action: str, quantity: int,
                                        trailing_percent: float, stop_price: Optional[float] = None):
        ib = ib_connection.get_ib()
        contract = await self.get_qualified_contract(symbol)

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

    async def get_contract_price(self, contract):
        """Get current market price for a qualified contract.

        Polls the ticker and returns as soon as any usable price arrives
        instead of always paying the full snapshot timeout.
        """
        ib = ib_connection.get_ib()
        ticker = ib.reqMktData(contract, '', False, False)
        try:
            deadline = asyncio.get_event_loop().time() + SNAPSHOT_TIMEOUT
            while True:
                await asyncio.sleep(SNAPSHOT_POLL)
                for candidate in (ticker.marketPrice(), ticker.last, ticker.close):
                    if self._valid_price(candidate):
                        return float(candidate)
                if asyncio.get_event_loop().time() >= deadline:
                    break
        finally:
            ib.cancelMktData(contract)

        raise Exception(f"Could not get price for {contract.symbol}")

    async def get_stock_price(self, symbol: str):
        """Get current market price for a stock."""
        contract = await self.get_qualified_contract(symbol)
        return await self.get_contract_price(contract)

    async def _check_shortable(self, contract) -> bool:
        """Whether a stock can be sold short, defaulting to True when unknown.

        Generic tick 236 reports shortable share counts; only an explicit
        "no shares available" answer counts as not shortable.
        """
        try:
            ib = ib_connection.get_ib()
            ticker = ib.reqMktData(contract, '236', False, False)
            try:
                deadline = asyncio.get_event_loop().time() + 0.5
                while ticker.shortableShares is None and \
                        asyncio.get_event_loop().time() < deadline:
                    await asyncio.sleep(SNAPSHOT_POLL)
            finally:
                ib.cancelMktData(contract)
            if ticker.shortableShares is not None and ticker.shortableShares <= 0:
                return False
            return True
        except Exception:
            return True  # Default to True if check fails

    def _get_position(self, symbol: str):
        """Current stock position for a symbol (options/futures on the same
        underlying are ignored — quick orders trade the stock)."""
        ib = ib_connection.get_ib()
        for pos in ib.positions():
            if pos.contract.symbol == symbol and pos.contract.secType == 'STK':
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

        contract = await self.get_qualified_contract(symbol)
        price = await self.get_contract_price(contract)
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
