import asyncio
import logging
import math
from collections import defaultdict
from datetime import UTC

from ib_async import OrderStatus, Trade

from app.core import clock, market_calendar
from app.core.errors import (
    AppError,
    BadRequestError,
    NotConnectedError,
    NotFoundError,
    PortfolioNotSyncedError,
)
from app.core.ib.ib_connection import ib_connection
from app.core.ib.ib_numbers import num, qty
from app.core.ib.polling import poll_until
from app.core.orders import arrivals
from app.core.orders.order_tags import ORDER_REF, tagged
from app.services.orders import order_verdict, session_orders
from app.services.orders.order_service import foreign_order_text, is_foreign, order_service

# Marketable-limit buffer past the touch (bid for sells, ask for buys) used to
# cross the spread when closing outside RTH, where market orders are rejected.

# How long to wait for resting exit orders to confirm cancellation before
# re-reading the position and flattening what's left.
CANCEL_CONFIRM_TIMEOUT = 3.0
CLOSE_ALL_PASSES = 3  # close-all re-reads the positions after each pass for ones opened meanwhile


def _current_session() -> str:
    return market_calendar.session(market_calendar.now_ny())


log = logging.getLogger(__name__)

RESYNC_AFTER = 10.0  # s a held position may be missing from the portfolio before it is re-requested
RESYNC_EVERY = 60.0  # s between two re-requests of the account updates
# A fresh fill: TWS sends the position, then the portfolio row. 12-07 10:49:25 a new DIA position's row came ~1 s
# later and two algos' /positions reads in between got a 503 (error lines + Discord alerts). A gap younger than this
# is waited out (polled) before the read refuses; an older one (12-04: rows missing for minutes) refuses at once.
FILL_SETTLE_S = 2.0
FILL_SETTLE_POLLS = 20
FILL_SETTLE_POLL_S = FILL_SETTLE_S / FILL_SETTLE_POLLS
_missing_since: dict[
    int, float
] = {}  # conId -> when ib.positions() first held it without a portfolio row
_resync_at = -RESYNC_EVERY
_resync_tasks: set = set()
_resync_count = 0  # account-update re-requests on this backend's life


# TWS's position list can miss a fill for up to 2 s, mostly one that opens a position (12-20..24: 95 of 430
# fills, the longest 2.0 s; until then it shows 0, or the count without the shares bought just before).
POSITIONS_LAG_S = 2.1


async def _position_list_settled(symbol: str | None = None) -> None:
    """Wait until the latest fill of the stock (None: of any) is ``POSITIONS_LAG_S`` old, at most
    that long: a close that reads the list earlier finds no position, or takes an algo's part of
    one for all of it and cancels the others' stops too."""
    times = [
        f.time
        for f in ib_connection.get_ib().fills()
        if symbol in (None, f.contract.symbol) and f.contract.secType == "STK"
    ]
    if times:
        wait = POSITIONS_LAG_S - (clock.now(UTC) - max(times)).total_seconds()
        if wait > 0:
            await asyncio.sleep(min(wait, POSITIONS_LAG_S))


def _unreported(ib) -> list[str]:
    """Symbols TWS reports as held (``ib.positions()``) that its portfolio stream doesn't
    (``ib.portfolio()``). The two arrive ~0.1 s apart; after TWS restarted itself on 12-04 the
    positions came back and the portfolio never did, so /positions answered an empty list and an
    algo that read it shrank its ownership ledger to nothing."""
    held = {p.contract.conId: p.contract.symbol for p in ib.positions() if qty(p.position)}
    shown = {i.contract.conId for i in ib.portfolio() if qty(i.position)}
    now = clock.monotonic()
    for con_id in [c for c in _missing_since if c not in held or c in shown]:
        del _missing_since[con_id]
    missing = sorted(held[c] for c in held if c not in shown)
    for con_id in held:
        if con_id not in shown:
            _missing_since.setdefault(con_id, now)
    return missing


def _resync(ib) -> None:
    """Re-request the account updates (which carry the portfolio rows) once the gap has lasted
    RESYNC_AFTER, at most every RESYNC_EVERY; in the background, never awaited by the read."""
    global _resync_at, _resync_count
    now = clock.monotonic()
    if not _missing_since or now - min(_missing_since.values()) < RESYNC_AFTER:
        return
    if now - _resync_at < RESYNC_EVERY:
        return
    _resync_at = now
    _resync_count += 1
    accounts = sorted({p.account for p in ib.positions() if qty(p.position)})
    for account in accounts:
        log.warning(
            "portfolio misses held positions for %ss: re-requesting account updates", RESYNC_AFTER
        )
        try:
            task = asyncio.get_running_loop().create_task(_request_updates(ib, account))
        except RuntimeError:  # no running loop (a sync caller): the next read retries
            return
        _resync_tasks.add(task)
        task.add_done_callback(_resync_tasks.discard)


async def _request_updates(ib, account: str) -> None:
    try:
        await asyncio.wait_for(ib.reqAccountUpdatesAsync(account), 30)
    except Exception as e:  # the next read tries again after RESYNC_EVERY
        log.warning("account updates re-request failed: %s: %s", type(e).__name__, e)


def portfolio_status() -> dict | None:
    """/health's view of the gap /positions refuses: ``synced`` false while TWS holds a position its
    portfolio hasn't reported, the symbols, how long the oldest has been missing (s) and the
    account-update re-requests so far. Reading it also starts a due re-request, so the gap heals
    even while no algo reads positions. None while IB is disconnected."""
    if not ib_connection.connected:
        return None
    try:  # /health must answer whatever this read meets
        ib = ib_connection.get_ib()
        missing = _unreported(ib)
        if missing:
            _resync(ib)
    except Exception as e:
        log.warning("portfolio status unavailable: %s: %s", type(e).__name__, e)
        return None
    since = min(_missing_since.values()) if _missing_since else None
    return {
        "synced": not missing,
        "missing": missing,
        "missing_s": round(clock.monotonic() - since, 1) if since is not None else 0.0,
        "resyncs": _resync_count,
    }


def portfolio_items() -> list[dict]:
    """Portfolio rows with market value and P&L (shared by /positions and
    /account/portfolio). A 503 while TWS holds a position its portfolio hasn't reported:
    a partial list would read as "flat" there (an algo's ownership ledger shrinks to what a
    positions read shows; a failed read leaves it alone)."""
    ib = ib_connection.get_ib()
    missing = _unreported(ib)
    if missing:
        _resync(ib)
        raise PortfolioNotSyncedError(
            f"portfolio not synced: TWS holds {', '.join(missing)} without a portfolio row "
            "(e.g. just after TWS restarted); the account updates are re-requested"
        )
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


async def settled_portfolio_items() -> list[dict]:
    """``portfolio_items`` that first waits out a gap younger than FILL_SETTLE_S (a fill whose portfolio row is on
    its way), polling, so a read between the two messages doesn't answer 503; an older gap refuses as before."""
    for _ in range(FILL_SETTLE_POLLS):
        try:
            return portfolio_items()
        except PortfolioNotSyncedError:
            if (
                not _missing_since
                or clock.monotonic() - min(_missing_since.values()) >= FILL_SETTLE_S
            ):
                raise
        await asyncio.sleep(FILL_SETTLE_POLL_S)
    return portfolio_items()


# close-all's row statuses for a position it left open: the close failed, was refused, or the
# position was opened too late for its last pass. The route answers success false on any of them.
NOT_CLOSED = frozenset({"Error", "Refused", "Residual"})


class PositionService:
    def __init__(self) -> None:
        # One close at a time per contract: two closes of one position (a double click, flatten-all
        # while an algo's own close runs, the dashboard and an algo at once) each read the size, and
        # the second could sell it again after the first filled, flipping the position.
        self._close_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    def close_lock(self, con_id: int) -> asyncio.Lock:
        return self._close_locks[con_id]

    async def get_positions(self):
        return await settled_portfolio_items()

    @staticmethod
    def _stock_positions():
        """Open stock positions. Close endpoints are symbol-addressed and priced
        as stock, so options/futures sharing an underlying's symbol must never
        be matched (closing them as ``Stock(symbol)`` would trade the wrong
        instrument and open a naked stock position)."""
        ib = ib_connection.get_ib()
        return [p for p in ib.positions() if p.contract.secType == "STK" and qty(p.position)]

    async def close_position(self, symbol: str, shares: int | None = None):
        """Close the stock position in ``symbol``: all of it, or with ``shares`` (signed: + long,
        - short) at most those, what an algo holds of a position others share (IB nets an account's
        shares by symbol). A position on the other side isn't the caller's: NotFoundError."""
        await _position_list_settled(symbol)
        position = next((p for p in self._stock_positions() if p.contract.symbol == symbol), None)
        if not position:
            raise NotFoundError(f"No stock position found for symbol: {symbol}")
        if shares is not None and (shares > 0) != (qty(position.position) > 0):
            side = "long" if shares > 0 else "short"
            raise NotFoundError(f"No {side} stock position found for symbol: {symbol}")
        ib_connection.order_ib()  # offline: fail now, not after a 15 s refresh timeout
        async with self.close_lock(position.contract.conId):
            # TWS's list as of now or no close (``refresh_open_orders``): the cache can miss
            # another client's stop, which would work on against the flat position.
            await order_service.refresh_open_orders(strict=True)
            row, trade = await self._close(position, _current_session(), shares)
            if trade is not None:
                await order_verdict.require_accepted(trade, symbol, row["cancelledOrders"])
                row["status"] = trade.orderStatus.status
            return row

    @staticmethod
    def _foreign_orders_on(position) -> list[int]:
        """Ids of other clients' working orders on the position's contract and account, in
        ib_async's open-order list as it stands (no request)."""
        ib = ib_connection.get_ib()
        return [
            t.order.orderId
            for t in ib.openTrades()
            if t.contract.conId == position.contract.conId
            and (not t.order.account or t.order.account == position.account)
            and is_foreign(ib, t.order)
        ]

    async def cancel_resting_exits(self, position, only_ref: str | None = None) -> list[int]:
        """Cancel this process's open orders on the position's contract before it is closed.

        Exit side (a protective SELL stop on a long, an earlier close still working): once the
        position is flat a stop that triggers opens a fresh short nobody asked for, and a second
        close would double-sell. Same side (a partly filled entry still working): its remainder
        would fill into a new position after the close, with no stop. Another client's exit-side
        order refuses the close (our cancel can't remove it); another client's same-side order is
        left alone. Every cancel must be confirmed: a close sent while a stop may still fill can
        oversell into the reverse position, so an unconfirmed cancel refuses the close (503).

        ``only_ref``: just the orders with this tag. The others protect shares that stay.
        """
        ib = ib_connection.get_ib()
        exit_action = "SELL" if qty(position.position) > 0 else "BUY"
        on_contract = [
            t
            for t in ib.openTrades()
            if t.contract.conId == position.contract.conId
            and (not t.order.account or t.order.account == position.account)
        ]
        resting = [
            t for t in on_contract if t.order.action == exit_action or not is_foreign(ib, t.order)
        ]
        if only_ref is not None:
            resting = [t for t in resting if t.order.orderRef == only_ref]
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
        if resting and not await poll_until(
            lambda: all(t.isDone() for t in resting), CANCEL_CONFIRM_TIMEOUT
        ):
            waiting = [t.order.orderId for t in resting if not t.isDone()]
            raise NotConnectedError(
                f"{position.contract.symbol}: not closed, IB hasn't confirmed the cancel of "
                f"order(s) {waiting} within {CANCEL_CONFIRM_TIMEOUT:g} s; try again"
            )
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

    async def _close(
        self, position, session: str, shares: int | None = None
    ) -> tuple[dict, Trade | None]:
        """Send the order that flattens one position, using its own contract (exact conId) in the
        account that holds it: (its row, the trade, None if already flat). IB may still refuse
        the order: the caller waits for the verdict (``order_verdict``). Expects open orders to be freshly synced (close-all after a failed
        read: the cache, showing no other client's order on the contract).

        ``shares``: at most these. When the account holds more, only the caller's own orders (its
        tag) are cancelled, and what they sold until their cancel counts as closed."""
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
        part = shares is not None and abs(shares) < abs(self.live_quantity(position))
        ref = (ORDER_REF.get() or "") if part else None
        exits = [
            t
            for t in ib.openTrades()
            if part
            and t.contract.conId == position.contract.conId
            and t.order.orderRef == ref
            and t.order.action == ("SELL" if held > 0 else "BUY")
        ]
        before = sum(qty(t.orderStatus.filled) for t in exits)
        cancelled = await self.cancel_resting_exits(position, ref)
        # Always the size as it stands now, not as read before the open-orders refresh (up to
        # 15 s) and the cancels: a fill meanwhile (another client's close, a stop) changed it.
        signed_qty = self.live_quantity(position)
        quantity = math.floor(abs(signed_qty) + 1e-9)
        if shares is not None:
            sold = sum(qty(t.orderStatus.filled) for t in exits) - before  # while cancelling
            quantity = min(quantity, int(abs(shares) - sold))
        if not signed_qty or (signed_qty > 0) != (held > 0) or quantity < 1:
            return {
                "orderId": None,
                "symbol": symbol,
                "quantity": 0,
                "status": "AlreadyFlat",
                "cancelledOrders": cancelled,
            }, None
        remainder = None if part else round(abs(signed_qty) - quantity, 6) or None
        action = "SELL" if signed_qty > 0 else "BUY"

        contract = session_orders.routed(position.contract, session)
        order, order_type, limit_price = await session_orders.session_order(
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
        }, trade

    async def close_all_positions(self):
        """Close every stock position. Each symbol is attempted independently:
        one failure (e.g. no price outside RTH) must not leave the remaining
        positions open. Failures are reported per symbol with status 'Error'.

        Each close reads TWS's open-order list again under its position's close lock, as a single
        close does: one read for the whole list aged by every close before it (each can wait
        ``CANCEL_CONFIRM_TIMEOUT`` for its cancels), and the algos keep running meanwhile. The kill
        switch may be needed exactly while TWS is slow, so a read TWS doesn't answer doesn't stop
        it: from then on (no further read, which would cost each position the read's timeout) each
        position whose cached list (ours complete, another client's as of the last read) shows
        another client's order working on it is refused (status 'Refused', nothing cancelled or
        sent), and the rest are closed, their rows marked with ``warning``.

        The positions are read again after each pass: one opened meanwhile (an algo's entry) gets
        the next pass, up to ``CLOSE_ALL_PASSES``; one a pass already handled is not closed again
        (its close may still be filling). What is still unhandled after the last pass is reported
        with status 'Residual'.

        IB's verdict on the closes is awaited once, after the last is sent, so no position waits
        for another's: one IB refused is an 'Error' row."""
        ib_connection.order_ib()
        session = _current_session()
        state: dict = {"unread": None}
        results: list[dict] = []
        sent: list[tuple[dict, Trade]] = []
        handled: set[tuple[str, int]] = set()

        def todo():
            return [
                p for p in self._stock_positions() if (p.account, p.contract.conId) not in handled
            ]

        for _ in range(CLOSE_ALL_PASSES):
            positions = todo()
            if not positions:  # nothing left, or not listed yet: an entry filled a moment ago
                await _position_list_settled()
                positions = todo()
            if not positions:
                break
            for position in positions:
                handled.add((position.account, position.contract.conId))
                row, trade = await self._close_one(position, session, state)
                results.append(row)
                if trade is not None:
                    sent.append((row, trade))
        residual = [
            {
                "symbol": p.contract.symbol,
                "status": "Residual",
                "error": (
                    f"opened while close-all ran its {CLOSE_ALL_PASSES} passes (an algo still "
                    "entering?): not closed; stop the algos, then close again"
                ),
            }
            for p in todo()
        ]
        await order_verdict.settle([trade for _, trade in sent])
        for row, trade in sent:
            row["status"] = trade.orderStatus.status
            if reason := order_verdict.refusal(trade):
                row["status"] = "Error"
                row["error"] = order_verdict.not_closed_text(reason, row["cancelledOrders"])
        return results + residual

    async def _close_one(self, position, session: str, state: dict) -> tuple[dict, Trade | None]:
        """One close of close-all, on TWS's open-order list read now, or once a read has failed
        (``state['unread']``) on the cached list, refused if that shows another client's order."""
        symbol = position.contract.symbol
        try:
            async with self.close_lock(position.contract.conId):
                if state["unread"] is None:
                    try:
                        await order_service.refresh_open_orders(strict=True)  # as close_position
                    except AppError as e:
                        state["unread"] = str(e)
                        log.warning("close-all on the cached open-order list: %s", e)
                if state["unread"] is not None:
                    foreign = self._foreign_orders_on(position)
                    if foreign:
                        return {
                            "symbol": symbol,
                            "status": "Refused",
                            "error": (
                                "not closed: TWS's open-order list couldn't be read and another "
                                f"client's order(s) {foreign} work on it; nothing was cancelled or "
                                "sent, close it again once TWS answers"
                            ),
                        }, None
                row, trade = await self._close(position, session)
            if state["unread"] is not None:
                row = row | {
                    "warning": (
                        "TWS's open-order list couldn't be read: closed on the last list "
                        "read, which showed no other client's order on it"
                    )
                }
            return row, trade
        except Exception as e:
            return {"symbol": symbol, "status": "Error", "error": str(e)}, None


position_service = PositionService()
