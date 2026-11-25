import math
from copy import copy

from ib_async import LimitOrder, MarketOrder

from app.core import market_calendar
from app.core.errors import (
    BadRequestError,
    MarketDataError,
    NotFoundError,
    UpstreamTimeoutError,
)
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

# Order types that wait for a trigger price away from the market; anything else
# (a close still working, a take-profit) can fill beside a new close.
STOP_TYPES = ("STP", "TRAIL", "FIX PEGGED")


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
            "position": item.position,
            "avgCost": item.averageCost,
            "marketPrice": item.marketPrice,
            "marketValue": item.marketValue,
            "unrealizedPNL": item.unrealizedPNL,
            "realizedPNL": item.realizedPNL,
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


def _is_stop(trade) -> bool:
    return str(getattr(trade.order, "orderType", "")).startswith(STOP_TYPES)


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
        so the close quantity is re-read afterwards. Stops go last: an order
        that may still fill next to the new one (``_refuse_if_still_working``)
        raises while they still protect the position.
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
        stops = [t for t in resting if _is_stop(t)]
        for batch in ([t for t in resting if not _is_stop(t)], stops):
            for t in batch:
                ib.cancelOrder(t.order)
            if batch:
                await poll_until(lambda b=batch: all(t.isDone() for t in b), CANCEL_CONFIRM_TIMEOUT)
            if batch is not stops:
                await self._refuse_if_still_working(ib, batch)
        return [t.order.orderId for t in resting]

    @staticmethod
    async def _refuse_if_still_working(ib, others) -> None:
        """Refuse (504) to place a close beside one of our non-stop orders whose
        cancel isn't confirmed and which TWS still lists: both could fill and flip the
        position (2026-11-24: an outage left closes unconfirmed, and algos retry
        every tick). Not blocked by: an order only our cache still has, or
        another client's order (IB lets a client cancel only its own, so that
        cancel would never confirm)."""
        own = getattr(getattr(ib, "client", None), "clientId", None)
        risky = [t for t in others if not t.isDone() and getattr(t.order, "clientId", own) == own]
        if not risky:
            return
        try:
            live = await order_service.all_open_orders()
        except Exception:
            at_tws = None  # unknown: assume they work
        else:
            at_tws = {id(t) for t in live}
        ids = [
            t.order.orderId for t in risky if not t.isDone() and (at_tws is None or id(t) in at_tws)
        ]
        if ids:
            raise UpstreamTimeoutError(
                f"{risky[0].contract.symbol}: cancel of order(s) {ids} not confirmed by IBKR; "
                "a new close could fill as well. Try again in a moment."
            )

    @staticmethod
    def live_quantity(position) -> float:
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
        ib = ib_connection.order_ib()  # before any exit is cancelled
        symbol = position.contract.symbol
        # IB rejects fractional-share orders placed through the API (error
        # 10243), so only whole shares can be closed here. Check before
        # cancelling anything: a fraction-only position keeps its exits.
        if abs(position.position) < 1:
            raise BadRequestError(
                f"{symbol}: {abs(position.position):g}-share position is fractional; IB "
                "doesn't accept fractional orders via the API. Close it in TWS."
            )
        cancelled = await self.cancel_resting_exits(position)
        signed_qty = self.live_quantity(position) if cancelled else position.position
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
