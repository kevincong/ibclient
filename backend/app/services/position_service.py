import math
from copy import copy

from ib_async import LimitOrder, MarketOrder, OrderStatus

from app.core import arrivals, market_calendar
from app.core.errors import BadRequestError, MarketDataError, NotFoundError
from app.core.ib_connection import ib_connection
from app.core.ib_numbers import num, qty
from app.core.order_tags import tagged
from app.core.polling import poll_until
from app.core.routing import OVERNIGHT_VENUE
from app.core.ticks import round_to_tick
from app.services.market_service import market_service
from app.services.order_service import foreign_order_text, is_foreign, order_service

# Marketable-limit buffer past the touch (bid for sells, ask for buys) used to
# cross the spread when closing outside RTH, where market orders are rejected.
EXT_HOURS_SLIPPAGE_PCT = 0.005

# How long to wait for resting exit orders to confirm cancellation before
# re-reading the position and flattening what's left.
CANCEL_CONFIRM_TIMEOUT = 3.0


def _current_session() -> str:
    return market_calendar.session(market_calendar.now_ny())


def portfolio_items() -> list[dict]:
    """Portfolio rows with market value and P&L (shared by /positions and
    /account/portfolio)."""
    ib = ib_connection.get_ib()
    rows = []
    for item in ib.portfolio():
        c = item.contract
        row = {
            "account": item.account,
            "symbol": c.symbol,
            "secType": c.secType,
            "conId": c.conId,
            "localSymbol": c.localSymbol or None,
            "position": num(item.position),
            "avgCost": num(item.averageCost),
            "marketPrice": num(item.marketPrice),
            "marketValue": num(item.marketValue),
            "unrealizedPNL": num(item.unrealizedPNL),
            "realizedPNL": num(item.realizedPNL),
        }
        if c.secType == "OPT":
            row |= {
                "expiry": c.lastTradeDateOrContractMonth,
                "strike": c.strike,
                "right": c.right,
                "multiplier": c.multiplier,
            }
        rows.append(row)
    return rows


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
        return [p for p in ib.positions() if p.contract.secType == "STK" and qty(p.position)]

    async def close_position(self, symbol: str):
        position = next((p for p in self._stock_positions() if p.contract.symbol == symbol), None)
        if not position:
            raise NotFoundError(f"No stock position found for symbol: {symbol}")
        ib_connection.order_ib()  # offline: fail now, not after a 15 s refresh timeout
        await order_service.refresh_open_orders()
        return await self._close(position, _current_session())

    async def cancel_resting_exits(self, position) -> list[int]:
        """Cancel open orders that would trade *against* this position (e.g.
        a protective SELL stop on a long, or an earlier close still working).

        Once the position is flat those orders are orphans: a stop that
        triggers later opens a fresh short (or long) nobody asked for, and a
        second close request would double-sell. Cancelling first and waiting
        for confirmation also tells us whether one of them filled meanwhile,
        so the close quantity is re-read afterwards.
        """
        ib = ib_connection.get_ib()
        exit_action = "SELL" if qty(position.position) > 0 else "BUY"
        resting = [
            t
            for t in ib.openTrades()
            if t.contract.conId == position.contract.conId
            and t.order.action == exit_action
            and (not t.order.account or t.order.account == position.account)
        ]
        foreign = [t for t in resting if is_foreign(ib, t.order)]
        if foreign:
            # IB won't take our cancel for another client's order (error
            # 10147) and it keeps working: closing anyway would leave e.g. a
            # TWS stop that opens a fresh position when it triggers.
            raise BadRequestError(
                f"{position.contract.symbol}: not closed, "
                + foreign_order_text(foreign[0].order, "cancel it")
                + ", then close again"
            )
        for t in resting:
            # A cancel already on its way (e.g. an algo cancelled its stop just before asking
            # for the close) is only waited for: IB refuses a second one (error 10148).
            if t.orderStatus.status != OrderStatus.PendingCancel:
                ib.cancelOrder(t.order)
        if resting:
            await poll_until(lambda: all(t.isDone() for t in resting), CANCEL_CONFIRM_TIMEOUT)
        return [t.order.orderId for t in resting]

    @staticmethod
    def live_quantity(position) -> float:
        """Current size of the same (account, conId) position."""
        ib = ib_connection.get_ib()
        return next(
            (
                qty(p.position)
                for p in ib.positions()
                if p.account == position.account and p.contract.conId == position.contract.conId
            ),
            0.0,
        )

    async def _close(self, position, session: str) -> dict:
        """Flatten one position using its own contract (exact conId) in the
        account that holds it. Expects open orders to be freshly synced."""
        ib = ib_connection.order_ib()  # before any exit is cancelled
        symbol = position.contract.symbol
        # IB rejects fractional-share orders placed through the API (error
        # 10243), so only whole shares can be closed here. Check before
        # cancelling anything: a fraction-only position keeps its exits.
        held = qty(position.position)
        if abs(held) < 1:
            raise BadRequestError(
                f"{symbol}: {abs(held):g}-share position is fractional; IB "
                "doesn't accept fractional orders via the API. Close it in TWS."
            )
        cancelled = await self.cancel_resting_exits(position)
        signed_qty = self.live_quantity(position) if cancelled else held
        if not signed_qty or (signed_qty > 0) != (held > 0):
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
        trade = arrivals.place(ib, contract, tagged(order))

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
        ib_connection.order_ib()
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
