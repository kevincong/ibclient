"""Who placed an order: IB's ``orderRef`` on every order this backend sends.

The tag is per request — ``X-Order-Ref`` on REST calls (the algos send
``algo:<key>``, the dashboard ``manual:dashboard``), ``manual:mcp`` for MCP
tool calls — so TWS, open orders and executions show where each order came
from, and an algo can tell its own fills from manual ones.
"""

import re
from contextvars import ContextVar

ORDER_REF: ContextVar[str | None] = ContextVar("order_ref", default=None)
ALGO_PREFIX = "algo:"
# The key of an algo whose trades a language model decides starts with this.
AGENT_PREFIX = "agent_"
# Agents cleared to trade a live account, by key. Every other agent trades paper accounts only.
# Clearing one is a reviewed change of this line, for that agent alone; no setting does it.
LIVE_AGENTS: frozenset[str] = frozenset()
_SAFE = re.compile(r"[^A-Za-z0-9:._-]")


def algo_ref(key: str) -> str:
    """The tag an algo's orders carry: ``algo:<key>``."""
    return f"{ALGO_PREFIX}{key}"


def algo_key(ref: str | None) -> str | None:
    """The algo key of an ``algo:<key>`` tag; None for anything else (a
    manual tag, an untagged TWS order)."""
    return ref[len(ALGO_PREFIX) :] if ref and ref.startswith(ALGO_PREFIX) else None


def paper_only(ref: str | None) -> bool:
    """True for the tag of an agent (an algo key starting ``agent_``) not cleared for live: the
    backend places its orders on a paper account only (``ib_connection.order_ib``)."""
    key = algo_key(ref) or ref or ""
    return key.startswith(AGENT_PREFIX) and key not in LIVE_AGENTS


def clean(ref: str | None) -> str | None:
    """Printable, short tag (IB shows it in TWS), or None."""
    if not ref:
        return None
    ref = _SAFE.sub("", ref)[:40]
    return ref or None


def tagged(order):
    """Stamp the current request's tag on an IB order (in place) and return it.

    Every order the backend places passes here, so it also gives an order without a time in
    force DAY: ib_async 3 sends an unset ``tif`` as an empty string, which TWS refuses
    (error 10052, "Invalid time in force:Empty"); over ib_async 2's protocol TWS read it as
    DAY."""
    ref = ORDER_REF.get()
    if ref and not order.orderRef:
        order.orderRef = ref
    if not order.tif:
        order.tif = "DAY"
    return order
