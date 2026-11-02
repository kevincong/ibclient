import math
from copy import copy

from ib_async import LimitOrder, MarketOrder

from app.core import market_calendar
from app.core.errors import BadRequestError, MarketDataError, NotFoundError
from app.core.ib_connection import ib_connection
from app.core.order_tags import tagged
from app.core.polling import poll_until
from app.core.ticks import round_to_tick
from app.services.market_service import market_service
from app.services.order_service import order_service

# Marketable-limit buffer past the touch (bid for sells, ask for buys) used to
# cross the spread when closing outside RTH, where market orders are rejected.
EXT_HOURS_SLIPPAGE_PCT = 0.005

# IBKR's overnight venue (20:00-04:00 ET); requires overnight trading permission.
OVERNIGHT_VENUE = "OVERNIGHT"

# How long to wait for resting exit orders to confirm cancellation before
# re-reading the position and flattening what's left.
CANCEL_CONFIRM_TIMEOUT = 3.0

# How long to wait for IB to accept or reject a closing order, so a rejection
# (e.g. error 10329 when TWS blocks API orders routed directly to OVERNIGHT)
# is reported instead of a close that silently never happened.
ACCEPT_TIMEOUT = 2.0
ACCEPTED_STATES = {"Submitted", "Filled"}


def _current_session() -> str:
    return market_calendar.session(market_calendar.now_ny())


def portfolio_items() -> list[dict]:
    """Portfolio rows with market value and P&L (shared by /positions and
    /account/portfolio)."""
    ib = ib_connection.get_ib()
    return [
        {
            "account": item.account,
            "symbol": item.contract.symbol,
            "secType": item.contract.secType,
            "position": item.position,
            "avgCost": item.averageCost,
            "marketPrice": item.marketPrice,
            "marketValue": item.marketValue,
            "unrealizedPNL": item.unrealizedPNL,
            "realizedPNL": item.realizedPNL,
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
        return [p for p in ib.positions() if p.contract.secType == "STK" and p.position]

    async def close_position(self, symbol: str):
        position = next((p for p in self._stock_positions() if p.contract.symbol == symbol), None)
        if not position:
            raise NotFoundError(f"No stock position found for symbol: {symbol}")
        await order_service.refresh_open_orders()
        return await self._close(position, _current_session())

    async def _cancel_resting_exits(self, position) -> list[int]:
        """Cancel open orders that would trade *against* this position (e.g.
        a protective SELL stop on a long, or an earlier close still working).

        Once the position is flat those orders are orphans: a stop that
        triggers later opens a fresh short (or long) nobody asked for, and a
        second close request would double-sell. Cancelling first and waiting
        for confirmation also tells us whether one of them filled meanwhile,
        so the close quantity is re-read afterwards.
        """
        ib = ib_connection.get_ib()
        exit_action = "SELL" if position.position > 0 else "BUY"
        resting = [
            t
            for t in ib.openTrades()
            if t.contract.conId == position.contract.conId
            and t.order.action == exit_action
            and (not t.order.account or t.order.account == position.account)
        ]
        for t in resting:
            ib.cancelOrder(t.order)
        if resting:
            await poll_until(lambda: all(t.isDone() for t in resting), CANCEL_CONFIRM_TIMEOUT)
        return [t.order.orderId for t in resting]

    @staticmethod
    def _live_quantity(position) -> float:
        """Current size of the same (account, conId) position."""
        ib = ib_connection.get_ib()
        return next(
            (
                p.position
                for p in ib.positions()
                if p.account == position.account and p.contract.conId == position.contract.conId
            ),
            0,
        )

    async def _close(self, position, session: str) -> dict:
        """Flatten one position using its own contract (exact conId) in the
        account that holds it. Expects open orders to be freshly synced."""
        ib = ib_connection.get_ib()
        symbol = position.contract.symbol
        # IB rejects fractional-share orders placed through the API (error
        # 10243), so only whole shares can be closed here. Check before
        # cancelling anything: a fraction-only position keeps its exits.
        if abs(position.position) < 1:
            raise BadRequestError(
                f"{symbol}: {abs(position.position):g}-share position is fractional; IB "
                "doesn't accept fractional orders via the API. Close it in TWS."
            )
        cancelled = await self._cancel_resting_exits(position)
        signed_qty = self._live_quantity(position) if cancelled else position.position
        if not signed_qty or (signed_qty > 0) != (position.position > 0):
            return {
                "orderId": None,
                "symbol": symbol,
                "quantity": 0,
                "status": "AlreadyFlat",
                "cancelledOrders": cancelled,
            }
        quantity = math.floor(abs(signed_qty) + 1e-9)
        remainder = round(abs(signed_qty) - quantity, 6) or None
        action = "SELL" if signed_qty > 0 else "BUY"

        # Position contracts arrive without a routable exchange; copy so the
        # ib_async-owned object isn't mutated.
        contract = copy(position.contract)
        contract.exchange = OVERNIGHT_VENUE if session == "OVERNIGHT" else "SMART"

        order, order_type, limit_price = await self._build_close_order(
            contract, action, quantity, session
        )
        order.account = position.account
        trade = ib.placeOrder(contract, tagged(order))
        await poll_until(
            lambda: trade.isDone() or trade.orderStatus.status in ACCEPTED_STATES,
            ACCEPT_TIMEOUT,
        )
        if trade.isDone() and not trade.orderStatus.filled:
            errors = [e.message for e in getattr(trade, "log", []) if e.errorCode]
            reason = errors[-1] if errors else trade.orderStatus.status
            raise BadRequestError(f"{symbol}: IB rejected the closing order: {reason}")

        return {
            "orderId": trade.order.orderId,
            "symbol": symbol,
            "action": action,
            "quantity": quantity,
            "orderType": order_type,
            "limitPrice": limit_price,
            "exchange": contract.exchange,
            "status": trade.orderStatus.status,
            "cancelledOrders": cancelled,
            # Shares left open because IB won't take fractional API orders.
            "fractionalRemainder": remainder,
        }

    async def _build_close_order(self, contract, action: str, quantity: float, session: str):
        """Build the order used to flatten a position.

        RTH: a plain market order. Otherwise (extended, overnight, or closed —
        where it queues for the next session) a marketable limit priced off
        the touch with ``outsideRth`` set, since market orders are rejected
        outside RTH.
        """
        if session == "RTH":
            return MarketOrder(action, quantity), "MARKET", None

        # Price off the SMART (consolidated) quote even when routing to the
        # OVERNIGHT venue: market data on the OVERNIGHT exchange needs its own
        # subscription (error 10168 without it), which left every overnight
        # close without a price.
        quote_contract = copy(contract)
        quote_contract.exchange = "SMART"
        quote = await market_service.get_contract_quote(quote_contract)
        if action == "SELL":
            ref = quote["bid"] or quote["last"]
            factor = 1 - EXT_HOURS_SLIPPAGE_PCT
        else:
            ref = quote["ask"] or quote["last"]
            factor = 1 + EXT_HOURS_SLIPPAGE_PCT
        if not ref:
            raise MarketDataError(f"No quote to price the closing order for {contract.symbol}")
        # Round toward the aggressive side so the limit stays marketable.
        limit_price = round_to_tick(ref * factor, "down" if action == "SELL" else "up")
        order = LimitOrder(action, quantity, limit_price)
        order.outsideRth = True
        return order, "LIMIT", limit_price

    async def close_all_positions(self):
        """Close every stock position. Each symbol is attempted independently:
        one failure (e.g. no price outside RTH) must not leave the remaining
        positions open. Failures are reported per symbol with status 'Error'."""
        session = _current_session()
        await order_service.refresh_open_orders()

        results = []
        for position in self._stock_positions():
            try:
                results.append(await self._close(position, session))
            except Exception as e:
                results.append(
                    {
                        "symbol": position.contract.symbol,
                        "status": "Error",
                        "error": str(e),
                    }
                )

        return results


position_service = PositionService()
