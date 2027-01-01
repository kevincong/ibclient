import asyncio
import logging

from ib_async import LimitOrder, MarketOrder, Order, StopLimitOrder, StopOrder
from ib_async._requests import SingletonKey  # no public way to drop a lost answer

from app.core import clock, market_calendar
from app.core.config import get_quick_order_amount
from app.core.errors import (
    AppError,
    BadRequestError,
    NotConnectedError,
    NotFoundError,
    UpstreamTimeoutError,
)
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection, ib_request
from app.core.ib.ib_numbers import num, qty
from app.core.ib.polling import poll_until
from app.core.orders import arrivals, day_loss, routing, stop_fills
from app.core.orders.order_tags import tagged
from app.core.orders.price_ticks import round_to_tick
from app.services.market.market_service import market_service
from app.services.orders import bracket_exits, order_verdict, session_orders

log = logging.getLogger(__name__)

WAIT_FILL_TIMEOUT = 20.0
WAIT_FILL_POLL = 0.15
OPEN_ORDERS_TIMEOUT = 5.0
# s of an unanswered open-order list, with TWS answering otherwise, before its answer counts as lost
OPEN_ORDERS_LOST_S = 30.0
# s: an unanswered streak nobody has added to for this long is no longer reported
OPEN_ORDERS_SILENT_STALE_S = 300.0


def _price(value) -> float | None:
    """Like num, but 0 also means 'not set' (e.g. auxPrice on a LMT order)."""
    return num(value) or None


def option_terms(contract) -> dict:
    """Strike / right / expiry of an option contract ({} for anything else),
    so clients can label option orders and fills."""
    if contract.secType != "OPT":
        return {}
    return {
        "expiry": contract.lastTradeDateOrContractMonth,
        "strike": contract.strike,
        "right": contract.right,
    }


def _progress(trade) -> dict:
    """How much of an order is done.

    After a reconnect (a backend restart, TWS's nightly one) IB lists the day's finished orders
    again without their status report: ``orderStatus.filled`` stays None and a filled order's
    ``totalQuantity`` is 0. Read as they are, all 154 filled orders of 2026-12-23 were "Filled,
    0 of 0". Their count is in the order's own ``filledQuantity``, the price in the executions."""
    o, s = trade.order, trade.orderStatus
    total, filled = qty(o.totalQuantity), num(s.filled)
    remaining, price = qty(s.remaining), qty(s.avgFillPrice)
    if filled is None:
        filled = qty(o.filledQuantity)
        total = total or filled
        remaining = total - filled
        # A combo's legs are executions too, at their own prices.
        own = [f.execution for f in trade.fills if f.contract.secType == trade.contract.secType]
        if shares := sum(qty(e.shares) for e in own):
            price = round(sum(qty(e.shares) * qty(e.price) for e in own) / shares, 6)
    return {"quantity": total, "filled": filled, "remaining": remaining, "avgFillPrice": price}


def trade_info(trade) -> dict:
    """Full status of one order: identity, prices, fill progress, and any
    IB messages (rejection reasons arrive as error log entries)."""
    o, s = trade.order, trade.orderStatus
    # TWS's own copy of the order (from its first echo): it renames a bracket's OCA
    # group, and later orders can only join the group under TWS's name. ib_async keeps
    # trade.order as sent, apart from the prices and stop state TWS manages.
    tws = trade.serverOrder or o
    return {
        "orderId": o.orderId,
        "permId": o.permId,
        "account": o.account,
        "symbol": trade.contract.symbol,
        "conId": trade.contract.conId,
        # STK / OPT / BAG (option combo): algos only manage their stock orders.
        "secType": trade.contract.secType,
        "localSymbol": trade.contract.localSymbol or None,
        **option_terms(trade.contract),
        "comboLegs": [
            {"conId": leg.conId, "ratio": leg.ratio, "action": leg.action}
            for leg in trade.contract.comboLegs or []
        ]
        or None,
        "action": o.action,
        "orderType": o.orderType,
        "limitPrice": _price(o.lmtPrice),
        "auxPrice": _price(o.auxPrice),
        "trailingPercent": _price(o.trailingPercent),
        "trailStopPrice": _price(o.trailStopPrice),
        # IB adjustable stop (bracket stop_adjust_*): at triggerPrice IB moves the stop to
        # adjustedStopPrice, or converts it to adjustedOrderType (a trail of adjustedTrailingAmount).
        "triggerPrice": _price(o.triggerPrice),
        "adjustedOrderType": o.adjustedOrderType or None,
        "adjustedStopPrice": _price(o.adjustedStopPrice),
        "adjustedTrailingAmount": _price(o.adjustedTrailingAmount),
        "tif": o.tif,
        "outsideRth": o.outsideRth,
        "parentId": o.parentId or None,
        "orderRef": o.orderRef or None,  # who placed it: algo:<key> / manual:<where>
        "ocaGroup": tws.ocaGroup or None,
        "ocaType": tws.ocaType or None,
        "status": s.status,
        **_progress(trade),
        "messages": [e.message for e in trade.log if e.errorCode],
    }


def own_client_id(ib) -> int | None:
    """This process's IB client id, or None if unknown (not connected)."""
    return getattr(getattr(ib, "client", None), "clientId", None)


def is_foreign(ib, order) -> bool:
    """An order another IB client placed (TWS is client 0): we can't cancel
    or modify it, IB only lets its own client do that."""
    own = own_client_id(ib)
    return own is not None and order.clientId is not None and order.clientId != own


def foreign_order_text(order, what: str) -> str:
    who = "TWS" if order.clientId == 0 else f"API client {order.clientId}"
    return (
        f"order {order.orderId} (permId {order.permId}) was placed by {who}; IB lets only "
        f"that client cancel it: {what} there or in TWS, or use cancel-all"
    )


# IB's Execution.lastLiquidity: whether the fill added liquidity (a resting order, rebated on
# IBKR Tiered) or removed it (took the quote, charged the venue fee); "routed" = sent on to another
# venue. Unknown / 0 -> None.
LIQUIDITY = {1: "add", 2: "remove", 3: "routed"}


def _current_session() -> str:
    return market_calendar.session(market_calendar.now_ny())


ON_CLOSE_OCA_TYPE = 3  # IB accepts an MOC / LOC in an OCA group only without block (12-14)


class OrderService:
    def __init__(self) -> None:
        self._open_orders_lock = asyncio.Lock()
        # The current run of unanswered open-order requests (clock.monotonic), for /health.
        self._silent_since: float | None = None
        self._silent_last = 0.0

    @staticmethod
    def _order_result(trade, **extra) -> dict:
        """Common response fields for a just-placed order."""
        return {
            "orderId": trade.order.orderId,
            "symbol": trade.contract.symbol,
            "action": trade.order.action,
            "quantity": int(num(trade.order.totalQuantity) or 0),
            "status": trade.orderStatus.status,
            **extra,
        }

    # --- order placement ---

    async def place_market_order(self, symbol: str, action: str, quantity: int):
        ib = ib_connection.order_ib()
        contract = await contracts.stock(symbol)
        day_loss.refuse_new(ib, [(contract, action, quantity)])
        trade = arrivals.place(ib, contract, tagged(MarketOrder(action, quantity)))
        return self._order_result(trade, orderType="MARKET")

    async def place_on_close_order(
        self,
        symbol: str,
        action: str,
        quantity: int,
        limit_price: float | None = None,
        oca_group: str | None = None,
        oca_type: int | None = None,
    ):
        """A market-on-close (MOC), or with ``limit_price`` a limit-on-close (LOC): it trades in the
        listing exchange's closing auction at the official close, paying no spread. The exchanges
        stop taking them before the close (NYSE 15:50, Nasdaq 15:55; earlier on an early close):
        IB refuses a late one, reported in the order's status. Never stamped with an arrival quote
        (``arrivals`` stamps MKT / LMT only): its benchmark is the closing price."""
        ib = ib_connection.order_ib()
        contract = await contracts.stock(symbol)
        day_loss.refuse_new(ib, [(contract, action, quantity)])
        order = Order(action=action, totalQuantity=quantity, orderType="MOC")
        if limit_price is not None:
            order.orderType = "LOC"
            order.lmtPrice = round_to_tick(limit_price)
        if oca_group:
            # IB refuses an on-close order in a blocking OCA group (types 1 / 2): "Rejected by
            # System: Invalid OCA handling method" (12-14: all 5 of gap's MOCs). Type 3, reduce
            # without block: a full fill of either leg reduces the other to nothing. Every order of
            # a group must share its type, so the stop it joins is placed with type 3 too.
            order.ocaGroup = oca_group
            order.ocaType = oca_type or ON_CLOSE_OCA_TYPE
        trade = arrivals.place(ib, contract, tagged(order))
        extra = {"limitPrice": order.lmtPrice} if limit_price is not None else {}
        return self._order_result(
            trade,
            orderType="LIMIT_ON_CLOSE" if limit_price is not None else "MARKET_ON_CLOSE",
            **extra,
        )

    async def place_limit_order(
        self,
        symbol: str,
        action: str,
        quantity: int,
        limit_price: float,
        outside_rth: bool = False,
        tif: str = "DAY",
        exchange: str = "SMART",
        wait_fill: bool = False,
        oca_group: str | None = None,
        oca_type: int | None = None,
    ):
        ib = ib_connection.order_ib()
        contract = await contracts.stock(symbol, exchange)
        day_loss.refuse_new(ib, [(contract, action, quantity)])
        limit_price = round_to_tick(limit_price)

        order = LimitOrder(action, quantity, limit_price)
        order.outsideRth = outside_rth
        order.tif = tif
        # 20:00-21:00 from 2026-12-06: only IBKR's EARLY session trades (app/core/orders/routing.py)
        order.includeEarly = routing.include_early(exchange, outside_rth)
        if oca_group:
            order.ocaGroup = oca_group
            order.ocaType = oca_type or 1
        trade = arrivals.place(ib, contract, tagged(order))

        if wait_fill:
            # Marketable limits usually fill in well under a second; a tight
            # poll returns the moment the order reaches a terminal state.
            # isDone() includes 'Inactive' (IB's status for a rejected order),
            # so a rejection returns immediately instead of after the timeout.
            await poll_until(trade.isDone, WAIT_FILL_TIMEOUT, WAIT_FILL_POLL)

        return self._order_result(
            trade,
            orderType="LIMIT",
            limitPrice=limit_price,
            outsideRth=outside_rth,
            tif=tif,
            exchange=exchange,
            filled=int(trade.orderStatus.filled or 0),
            avgFillPrice=float(trade.orderStatus.avgFillPrice or 0.0),
        )

    async def place_stop_order(
        self,
        symbol: str,
        action: str,
        quantity: int,
        stop_price: float,
        tif: str = "DAY",
        outside_rth: bool = False,
        limit_price: float | None = None,
    ):
        """A plain stop, or with ``limit_price`` a stop-limit: IB ignores
        outsideRth on a plain stop (warning 2109, it waits for the next
        regular session), while a stop-limit triggers and fills in extended
        hours (paper, 2026-11-25)."""
        ib = ib_connection.order_ib()
        contract = await contracts.stock(symbol)
        stop_price = round_to_tick(stop_price)
        if limit_price is None:
            order = StopOrder(action, quantity, stop_price, tif=tif, outsideRth=outside_rth)
            trade = arrivals.place(ib, contract, tagged(order))
            return self._order_result(trade, orderType="STOP", stopPrice=stop_price, tif=tif)
        limit_price = round_to_tick(limit_price)
        order = StopLimitOrder(
            action, quantity, limit_price, stop_price, tif=tif, outsideRth=outside_rth
        )
        trade = arrivals.place(ib, contract, tagged(order))
        return self._order_result(
            trade, orderType="STOP_LIMIT", stopPrice=stop_price, limitPrice=limit_price, tif=tif
        )

    async def place_trailing_stop_order(
        self,
        symbol: str,
        action: str,
        quantity: int,
        trailing_percent: float,
        stop_price: float | None = None,
        tif: str = "DAY",
        outside_rth: bool = False,
    ):
        ib = ib_connection.order_ib()
        contract = await contracts.stock(symbol)

        order = Order(
            action=action,
            totalQuantity=quantity,
            orderType="TRAIL",
            trailingPercent=trailing_percent,
            tif=tif,
            outsideRth=outside_rth,
        )
        # Optional fixed stop price: the trail starts here and only ratchets up.
        if stop_price is not None:
            stop_price = round_to_tick(stop_price)
            order.trailStopPrice = stop_price

        trade = arrivals.place(ib, contract, tagged(order))
        return self._order_result(
            trade,
            orderType="TRAIL",
            trailingPercent=trailing_percent,
            trailStopPrice=stop_price,
            tif=tif,
        )

    async def place_bracket_order(
        self,
        symbol: str,
        action: str,
        quantity: int,
        limit_price: float,
        stop_loss_price: float,
        take_profit_price: float | None = None,
        tif: str = "DAY",
        exit_tif: str | None = None,
        outside_rth: bool = False,
        wait_fill: bool = False,
        oca_type: int | None = None,
        stop_adjust_trigger_price: float | None = None,
        stop_adjust_stop_price: float | None = None,
        stop_adjust_trailing_amount: float | None = None,
    ):
        """Entry limit with an attached stop-loss (and optional take-profit
        limit) as one IB bracket. Children are sent untransmitted and go out
        with the last leg, so the stop is live at IB the moment the entry
        fills; IB OCA-links the children so one exit cancels the other.
        Without a take-profit this is an "entry with attached stop".

        ``exit_tif`` "GTC" keeps the exits working on later days while the entry
        stays ``tif``: a DAY stop ends with the day and leaves a position held
        overnight unprotected from then on.

        ``oca_type`` puts the exit legs in an explicit OCA group of that type
        (2 = "reduce the others by the filled amount"), so further exit
        orders can join it later. TWS may rename the group: read the stop's
        actual ``ocaGroup`` back from ``GET /orders/{id}``. (A partial
        take-profit can't be a bracket child — TWS resizes attached orders to
        the parent's quantity — so it joins the group as a separate order.)
        ``stop_adjust_*`` makes the stop an IB adjustable stop that IB moves
        (or converts to a trail) at the trigger."""
        ib = ib_connection.order_ib()
        contract = await contracts.stock(symbol)
        day_loss.refuse_new(ib, [(contract, action, quantity)])
        exit_action = "SELL" if action == "BUY" else "BUY"
        common = {"tif": tif, "outsideRth": outside_rth}
        limit_price = round_to_tick(limit_price)
        stop_loss_price = round_to_tick(stop_loss_price)

        parent = LimitOrder(
            action, quantity, limit_price, orderId=ib.client.getReqId(), transmit=False, **common
        )
        exits_common = {**common, "tif": exit_tif or tif}
        if oca_type:
            exits_common |= {"ocaGroup": f"bracket-{parent.orderId}", "ocaType": oca_type}
        legs = [parent]
        if take_profit_price is not None:
            take_profit_price = round_to_tick(take_profit_price)
            legs.append(
                LimitOrder(
                    exit_action,
                    quantity,
                    take_profit_price,
                    orderId=ib.client.getReqId(),
                    parentId=parent.orderId,
                    transmit=False,
                    **exits_common,
                )
            )
        stop = StopOrder(
            exit_action,
            quantity,
            stop_loss_price,
            orderId=ib.client.getReqId(),
            parentId=parent.orderId,
            transmit=True,
            **exits_common,
        )
        if stop_adjust_trigger_price is not None:
            stop.triggerPrice = round_to_tick(stop_adjust_trigger_price)
            stop.adjustedStopPrice = round_to_tick(stop_adjust_stop_price)
            if stop_adjust_trailing_amount is not None:
                stop.adjustedOrderType = "TRAIL"
                stop.adjustedTrailingAmount = round_to_tick(stop_adjust_trailing_amount)
                stop.adjustableTrailingUnit = 0  # amount, not percent
            else:
                stop.adjustedOrderType = "STP"
        legs.append(stop)
        trades = [arrivals.place(ib, contract, tagged(o)) for o in legs]
        parent_trade, stop_trade = trades[0], trades[-1]
        bracket_exits.watch(parent_trade, trades[1:])

        if wait_fill:
            await poll_until(parent_trade.isDone, WAIT_FILL_TIMEOUT, WAIT_FILL_POLL)

        return {
            "symbol": symbol,
            "action": action,
            "quantity": quantity,
            "parent": self._order_result(
                parent_trade,
                orderType="LIMIT",
                limitPrice=limit_price,
                filled=int(parent_trade.orderStatus.filled or 0),
                avgFillPrice=float(parent_trade.orderStatus.avgFillPrice or 0.0),
            ),
            "takeProfit": (
                self._order_result(trades[1], orderType="LIMIT", limitPrice=take_profit_price)
                if take_profit_price is not None
                else None
            ),
            "stopLoss": self._order_result(stop_trade, orderType="STOP", stopPrice=stop_loss_price),
        }

    # --- order tracking ---

    async def all_open_orders(self) -> list:
        """TWS's own list of every open order in the account, asked for now.

        One request at a time, each sent fresh: a caller that has just cancelled
        needs a list newer than its cancel (ib_async 2 also kept a single slot for
        the answer, so of two overlapping requests the first was never answered).
        An order missing from a list is taken for gone (``_retire_foreign_orders``).
        The wait for the lock counts toward the timeout, so a silent TWS can't
        build up a queue. ib_async 3 keeps a timed-out request waiting for its
        answer: the next answer TWS sends goes to it, the one after to the next
        caller (a TWS that hung answers what it held, in order)."""
        ib = ib_connection.get_ib()

        async def ask():
            async with self._open_orders_lock:
                return await ib.reqAllOpenOrdersAsync()

        try:
            orders = await ib_request(ask(), "open orders", OPEN_ORDERS_TIMEOUT)
        except UpstreamTimeoutError:
            now = clock.monotonic()
            # a miss long after the last one starts a new count: nobody asked in between
            if self._silent_since is None or now - self._silent_last > OPEN_ORDERS_SILENT_STALE_S:
                self._silent_since = now
            self._silent_last = now
            if now - self._silent_since >= OPEN_ORDERS_LOST_S and ib_connection.responsive:
                wrapper = getattr(ib, "wrapper", None)
                # TWS answers everything else: the answer was lost (2026-12-31, a dropped
                # server link), and ib_async hands each later one to the request still
                # expecting it, for ever while we keep asking. Stop expecting it.
                if wrapper is not None:
                    wrapper.requests.withdraw(SingletonKey("openOrders"))
                log.warning(
                    "open orders unanswered for %.0f s: no longer expecting the lost answer",
                    now - self._silent_since,
                )
            raise
        self._silent_since = None
        return orders

    def open_orders_status(self) -> dict:
        """``unanswered_s``: how long TWS has left the open-order list unanswered (None = it
        answers, or nobody has asked lately). Meanwhile closing a position is refused."""
        now = clock.monotonic()
        if self._silent_since is None or now - self._silent_last > OPEN_ORDERS_SILENT_STALE_S:
            return {"unanswered_s": None}
        return {"unanswered_s": round(now - self._silent_since)}

    async def refresh_open_orders(self, strict: bool = False):
        """Sync open orders from TWS (incl. ones placed outside this session).

        On failure fall back to ib_async's cached view, or with ``strict`` raise (the same 503 /
        504, saying nothing was sent). The cache is reliable for our own orders, which IB reports
        to us as they change, but not for other clients': a TWS or MCP-server stop placed since
        the last answered read isn't in it. A close decided on it could leave such a stop working
        against a flat position, and an algo's restart reconcile would read "no stop" and place a
        second one, so closes and the open-orders list use ``strict``."""
        ib = ib_connection.get_ib()
        try:
            live = await self.all_open_orders()
        except Exception as e:
            if strict:
                kind = type(e) if isinstance(e, AppError) else NotConnectedError
                raise kind(
                    f"TWS's open-order list couldn't be read ({e}): nothing was cancelled or "
                    "sent; try again"
                ) from e
            log.warning("reqAllOpenOrders failed; using cached open orders: %s", e)
        else:
            self._retire_foreign_orders(ib, live)
        return ib

    @staticmethod
    def _retire_foreign_orders(ib, live) -> None:
        """Close out cached orders of other API clients (an MCP server, TWS)
        that TWS no longer reports as open. IB sends order-status events only
        to the client that placed the order, so once such an order is
        cancelled or filled elsewhere ib_async would list it as working
        forever. Our own orders are left to their status events."""
        own = getattr(getattr(ib, "client", None), "clientId", None)
        if own is None:
            return
        still_open = {id(t) for t in live or []}
        for trade in ib.openTrades():
            order = trade.order
            if order.clientId == own or id(trade) in still_open:
                continue
            filled = sum(
                num(f.execution.shares) or 0.0
                for f in ib.fills()
                if f.execution.permId == order.permId
            )
            status = trade.orderStatus
            total = num(order.totalQuantity) or 0.0
            if order.permId and filled >= total > 0:
                status.status, status.filled, status.remaining = "Filled", filled, 0.0
            else:
                status.status = "Cancelled"
            log.info(
                "Order %s of client %s is no longer open at TWS: marked %s",
                order.orderId,
                order.clientId,
                status.status,
            )

    async def get_open_orders(self):
        """List live (open) orders so external clients can track/cancel them: TWS's list as of
        now, or a 503 / 504 (never the cache: a reconcile that reads "no stop working" places a
        second one; ``BackendClient.open_orders`` answers None on the error and asks again)."""
        ib = await self.refresh_open_orders(strict=True)
        return [trade_info(t) for t in ib.openTrades()]

    @staticmethod
    def _find_trade(ib, order_id: int):
        """The trade with this orderId, ours first: ids are per client, so an MCP server's order
        can carry the same number as one of ours (``cancel_order`` resolves it the same way)."""
        matches = [t for t in ib.trades() if t.order.orderId == order_id]
        own = [t for t in matches if not is_foreign(ib, t.order)]
        return (own or matches or [None])[0]

    async def get_order(self, order_id: int):
        """Status of one order placed this session (open or finished)."""
        ib = ib_connection.get_ib()
        trade = self._find_trade(ib, order_id)
        if trade is None:
            ib = await self.refresh_open_orders()
            trade = self._find_trade(ib, order_id)
        if trade is None:
            raise NotFoundError(f"Order {order_id} not found")
        return trade_info(trade) | arrivals.fields(trade.order.clientId, trade.order.orderId)

    async def cancel_order(self, order_id: int):
        """Cancel a live order by its orderId.

        IB order ids belong to the client that placed the order, and a client
        can cancel only its own: a cancel for another client's id is refused
        by IB (error 10147) while the order keeps working (paper test
        2026-11-26), and would hit our own order if it had the same id. So
        only our own orders are cancelled here; another client's order (TWS,
        an MCP server, the backend for an MCP server) is a 400 naming who
        placed it."""
        ib = await self.refresh_open_orders()
        matches = [t for t in ib.openTrades() if t.order.orderId == order_id]
        own = [t for t in matches if not is_foreign(ib, t.order)]
        if own:
            ib.cancelOrder(own[0].order)
            return {"orderId": order_id, "cancelled": True}
        if matches:
            raise BadRequestError(foreign_order_text(matches[0].order, "cancel it"))
        return {"orderId": order_id, "cancelled": False, "reason": "not found in open orders"}

    async def cancel_all_orders(self):
        """Kill switch: cancel every open order in the account (incl. ones
        placed from TWS or other clients) via IB's global cancel."""
        ib = ib_connection.get_ib()
        open_count = len(ib.openTrades())
        ib.reqGlobalCancel()
        return {"requested": True, "openOrdersBefore": open_count}

    async def get_executions(self):
        """Today's fills (IB reports executions since midnight), with
        commissions and realized P&L once the commission report arrives
        (ib_async answers with the Fill it stored for each execution, which
        carries the commission report)."""
        ib = ib_connection.get_ib()
        fills = await ib_request(ib.reqExecutionsAsync(), "executions")
        rows = []
        for f in fills:
            e = f.execution
            c = f.commissionReport
            rows.append(
                {
                    "execId": e.execId,
                    "time": e.time.isoformat() if e.time else None,
                    "account": e.acctNumber,
                    "symbol": f.contract.symbol,
                    "secType": f.contract.secType,
                    "localSymbol": f.contract.localSymbol or None,
                    **option_terms(f.contract),
                    "side": e.side,
                    "shares": float(e.shares),
                    "price": float(e.price),
                    "orderId": e.orderId,
                    "orderRef": e.orderRef or None,
                    "permId": e.permId,
                    "exchange": e.exchange,
                    "commission": num(c.commissionAndFees) if c and c.execId else None,
                    "realizedPNL": num(c.realizedPNL) if c and c.execId else None,
                    "liquidity": LIQUIDITY.get(e.lastLiquidity),
                    **arrivals.fields(e.clientId, e.orderId),
                    **stop_fills.fields(e.execId),
                }
            )
        rows.sort(key=lambda r: r["time"] or "")
        return rows

    # --- quick orders ---

    @staticmethod
    def _stock_position(symbol: str):
        """The stock position held in the symbol, or None (options/futures on the same
        underlying are ignored — quick orders trade the stock)."""
        ib = ib_connection.get_ib()
        return next(
            (
                p
                for p in ib.positions()
                if p.contract.symbol == symbol
                and p.contract.secType == "STK"
                and int(num(p.position) or 0)
            ),
            None,
        )

    def _get_position(self, symbol: str) -> int:
        """Current stock position for a symbol, whole shares signed (0 = none)."""
        position = self._stock_position(symbol)
        return int(num(position.position) or 0) if position else 0

    @staticmethod
    def _quick_plan(
        symbol: str, action: str, held: int, quantity: int, shortable: bool
    ) -> tuple[int, str]:
        """Shares to send and what the quick order does against a ``held`` position."""
        # position sign this order trades against (BUY opposes shorts, SELL longs)
        opposing = -held if action == "BUY" else held
        if opposing > 0:
            if shortable:
                return opposing + quantity, "reverse"
            return opposing, "exit_only"
        if action == "SELL" and held <= 0 and not shortable:
            raise BadRequestError(f"{symbol} is not shortable and no long position to exit")
        return quantity, "new_short" if (action == "SELL" and held <= 0) else "new"

    async def place_quick_order(self, symbol: str, action: str):
        """
        Place a quick order for the configured dollar amount: a market order in
        RTH, a marketable limit outside it (``session_orders``).

        If the order opposes an existing position: reverse it (exit + re-enter
        the other way) when the stock is shortable, otherwise just exit.
        SELL with no position opens a new short (shortable stocks only).

        An order against a position first cancels the working orders a close would
        (``position_service.cancel_resting_exits``: our exit-side stops and same-side entries,
        each cancel confirmed; another client's exit-side order refuses it), under the
        position's close lock, then sizes from the position as it stands: a quick SELL out
        of a long otherwise left the long's SELL stop working, which later sold again into
        a short nobody asked for.
        """
        ib = ib_connection.order_ib()
        order_amount = get_quick_order_amount()

        contract = await contracts.stock(symbol)
        # Sizing only needs an approximate price; fall back to the last bar
        # close when no live/delayed quote streams (weekends, overnight).
        price = await market_service.get_contract_price_or_last(contract)
        quantity = max(1, int(order_amount / price))
        shortable = await market_service.is_shortable(contract)

        position = self._stock_position(symbol)
        held = self._get_position(symbol)
        order_qty, order_kind = self._quick_plan(symbol, action, held, quantity, shortable)
        report = {"symbol": symbol, "price": price, "shortable": shortable}
        if position is None or order_kind not in ("reverse", "exit_only"):
            report |= {"current_position": held, "cancelledOrders": []}
            sent, _ = await self._send_quick(ib, contract, action, order_qty, order_kind, report)
            return sent

        from app.services.orders.position_service import position_service  # it imports this module

        async with position_service.close_lock(position.contract.conId):
            await self.refresh_open_orders(strict=True)
            cancelled = await position_service.cancel_resting_exits(position)
            # The size now: a stop that filled before its cancel landed changed it.
            held = int(position_service.live_quantity(position))
            report |= {"current_position": held, "cancelledOrders": cancelled}
            if order_kind == "exit_only" and (-held if action == "BUY" else held) <= 0:
                return report | {"status": "AlreadyFlat", "orders": []}
            order_qty, order_kind = self._quick_plan(symbol, action, held, quantity, shortable)
            sent, trade = await self._send_quick(
                ib, contract, action, order_qty, order_kind, report
            )
            await order_verdict.require_accepted(trade, symbol, cancelled)
            return sent

    @staticmethod
    async def _send_quick(ib, contract, action, order_qty, order_kind, report: dict):
        # A market order in RTH; outside it a marketable limit off the touch (routed to
        # the overnight venue at night), as a close is: a market order would rest until
        # the open.
        day_loss.refuse_new(ib, [(contract, action, order_qty)])
        session = _current_session()
        contract = session_orders.routed(contract, session)
        order, order_type, limit_price = await session_orders.session_order(
            contract, action, order_qty, session
        )
        trade = arrivals.place(ib, contract, tagged(order))
        return report | {
            "orders": [
                {
                    "orderId": trade.order.orderId,
                    "action": action,
                    "quantity": order_qty,
                    "type": order_kind,
                    "orderType": order_type,
                    "limitPrice": limit_price,
                    "exchange": contract.exchange,
                }
            ],
        }, trade


order_service = OrderService()
