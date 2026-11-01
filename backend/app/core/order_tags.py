"""Who placed an order: IB's ``orderRef`` on every order this backend sends.

The tag is per request — ``X-Order-Ref`` on REST calls (the algos send
``algo:<key>``, the dashboard ``manual:dashboard``), ``manual:mcp`` for MCP
tool calls — so TWS, open orders and executions show where each order came
from, and an algo can tell its own fills from manual ones.
"""

import re
from contextvars import ContextVar

ORDER_REF: ContextVar[str | None] = ContextVar("order_ref", default=None)
_SAFE = re.compile(r"[^A-Za-z0-9:._-]")


def clean(ref: str | None) -> str | None:
    """Printable, short tag (IB shows it in TWS), or None."""
    if not ref:
        return None
    ref = _SAFE.sub("", ref)[:40]
    return ref or None


def tagged(order):
    """Stamp the current request's tag on an IB order (in place) and return it."""
    ref = ORDER_REF.get()
    if ref and not order.orderRef:
        order.orderRef = ref
    return order
