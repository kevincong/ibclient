"""What IB made of an order just sent. ``placeOrder`` returns before IB has looked at it (status
PendingSubmit), so a rejection arrives after a caller that doesn't wait has answered "sent". For a
close that is the worst case: its protective stops are cancelled first, and an algo told "sent"
books the exit and stops watching the position, which IB still holds, with no stop."""

from ib_async import OrderStatus

from app.core.errors import BadRequestError
from app.core.ib.ib_numbers import num
from app.core.ib.polling import poll_until

# Paper, 2026-12-21..22, after placeOrder: market orders filled in 0.06 s (median) .. 1.7 s, 117 of 123
# limits within 2 s. An order still working after this is reported with its status, as before.
VERDICT_TIMEOUT = 2.0
VERDICT_POLL = 0.05


async def settle(trades: list) -> None:
    """Wait until IB has ended every order (filled, rejected, cancelled) and said why it ended an
    unfilled one (the text follows the status by ~1 ms), VERDICT_TIMEOUT at most."""

    def ended(trade) -> bool:
        return trade.isDone() and (refusal(trade) is None or bool(_reasons(trade)))

    if trades:
        await poll_until(lambda: all(ended(t) for t in trades), VERDICT_TIMEOUT, VERDICT_POLL)


def _reasons(trade) -> list[str]:
    return [e.message for e in getattr(trade, "log", []) if e.errorCode and e.message]


def refusal(trade) -> str | None:
    """Why IB ended the order without a single fill (its messages), or None: filled, partly filled
    or still working."""
    status = trade.orderStatus.status
    if not trade.isDone() or status == OrderStatus.Filled:
        return None
    if num(trade.orderStatus.filled) or getattr(trade, "fills", None):
        return None
    reasons = _reasons(trade)
    return f"IB ended order {trade.order.orderId} unfilled ({status})" + (
        f": {'; '.join(reasons)}" if reasons else ""
    )


def not_closed_text(reason: str, cancelled: list[int]) -> str:
    """The refusal of a close, saying what it leaves behind."""
    return f"not closed, {reason}" + (
        f"; its order(s) {cancelled} were cancelled for the close, so it may have no stop now"
        if cancelled
        else ""
    )


async def require_accepted(trade, what: str, cancelled: list[int]) -> None:
    """Wait for IB's verdict on a close; a BadRequestError (400) when IB refused it."""
    await settle([trade])
    if reason := refusal(trade):
        raise BadRequestError(f"{what}: {not_closed_text(reason, cancelled)}")
