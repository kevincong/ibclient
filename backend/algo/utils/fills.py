"""Realized P&L from the broker's fills (``/orders/executions``).

An algo's own running estimate of what it made (exit at the last position
price it saw, no fees) drifts from the truth: ``/positions/`` prices lag and
every round trip pays two commissions. IB puts the real figure, after fees,
on each closing fill (``realizedPNL``), and the backtester's broker does the
same, so a daily loss limit read from fills is the same number in both.
"""

import asyncio
from datetime import datetime

from app.core.orders.order_tags import algo_key


def _closing(execs, symbol, order_ref, exit_side, since):
    rows = [
        e
        for e in execs
        if e.get("symbol") == symbol
        and e.get("side") == exit_side
        and e.get("time")
        and datetime.fromisoformat(e["time"]) >= since
        and ((e.get("orderRef") or "") == order_ref or algo_key(e.get("orderRef") or "") is None)
    ]
    return sorted(rows, key=lambda e: datetime.fromisoformat(e["time"]))


def exit_realized(
    execs: list[dict], symbol: str, order_ref: str, exit_side: str, shares: float, since: datetime
) -> float | None:
    """IB's realized P&L, after both commissions, of the fills that closed a ``shares``-share
    position (the same fills as ``exit_fill``). None until fills for every share are there and
    each carries its ``realizedPNL`` (it comes with the commission report, just after the fill)."""
    got, total = 0.0, 0.0
    for e in _closing(execs, symbol, order_ref, exit_side, since):
        if got >= shares:
            break
        if e.get("realizedPNL") is None:
            return None
        got += float(e["shares"])
        total += float(e["realizedPNL"])
    return total if got >= shares else None


def realized_today(execs: list[dict], order_ref: str, now: datetime) -> float:
    """Today's realized P&L (after fees) on the symbols the algo tagged
    ``order_ref`` traded, including manual closes of them; other algos' fills
    and earlier days don't count. A fill whose commission report hasn't
    arrived yet carries no ``realizedPNL`` and counts as 0."""
    mine = {e["symbol"] for e in execs if e.get("orderRef") == order_ref}
    total = 0.0
    for e in execs:
        ref = e.get("orderRef") or ""
        if e["symbol"] not in mine or (algo_key(ref) is not None and ref != order_ref):
            continue
        if (
            e.get("time")
            and datetime.fromisoformat(e["time"]).astimezone(now.tzinfo).date() == now.date()
        ):
            total += e.get("realizedPNL") or 0.0
    return total


def traded_today(
    execs: list[dict],
    order_ref: str,
    now: datetime,
    side: str | None = None,
    since: datetime | None = None,
) -> set[str]:
    """Symbols with a fill of this algo's own orders (``order_ref``) on ``now``'s day, New York
    time: only on ``side`` ("BOT" / "SLD") and at or after ``since`` when given. What a restart
    can still learn of the day's trading when the algo's saved day state is gone."""
    out: set[str] = set()
    for e in execs:
        if e.get("orderRef") != order_ref or not e.get("time"):
            continue
        if side is not None and e.get("side") != side:
            continue
        t = datetime.fromisoformat(e["time"]).astimezone(now.tzinfo)
        if t.date() == now.date() and (since is None or t >= since):
            out.add(e["symbol"])
    return out


def exit_fill(
    execs: list[dict], symbol: str, order_ref: str, exit_side: str, shares: float, since: datetime
) -> float | None:
    """The average price of the fills that closed a ``shares``-share position in ``symbol``
    held since ``since``: fills on ``exit_side`` ("SLD" closes a long, "BOT" a short) at or
    after ``since``, the algo's own (``order_ref``) or untagged ones (a close by hand), never
    another algo's. None until fills for every share are there."""
    got, value = 0.0, 0.0
    for e in _closing(execs, symbol, order_ref, exit_side, since):
        take = min(float(e["shares"]), shares - got)
        if take <= 0:
            break
        got += take
        value += take * float(e["price"])
    return value / got if got >= shares else None


def order_realized(execs: list[dict], order_id, shares: float) -> float | None:
    """IB's realized P&L, after both commissions, of order ``order_id``'s fills when the
    order only closed shares (``shares`` = all it filled). None until fills for every share
    are there and each carries its ``realizedPNL``: it comes with the commission report, just
    after the fill, and an opening fill has none, so an order that also opened shares is None."""
    if order_id is None:
        return None
    rows = [e for e in execs if str(e.get("orderId")) == str(order_id)]
    if not rows or sum(float(e.get("shares") or 0) for e in rows) < shares:
        return None
    if any(e.get("realizedPNL") is None for e in rows):
        return None
    return sum(float(e["realizedPNL"]) for e in rows)


# How long a caller that has just sent a close waits for its fills: IB reports them about a second
# after the order (12-08: gap's 15:55 close of SAIL was sent 15:55:14, filled 15:55:15).
EXIT_FILL_READS = 6
EXIT_FILL_PAUSE = 1.0


async def read_exit_fill(
    executions, symbol: str, order_ref: str, exit_side: str, shares: float, since: datetime
) -> float | None:
    """``exit_fill`` from ``await executions()`` (the client's), read again every
    ``EXIT_FILL_PAUSE`` seconds, at most ``EXIT_FILL_READS`` times, until fills for every share
    are in: for a caller that has just sent the close, whose fills IB reports a moment later.
    An unreachable backend (None) is not waited for."""
    for attempt in range(EXIT_FILL_READS):
        execs = await executions()
        price = exit_fill(execs or [], symbol, order_ref, exit_side, shares, since)
        if price is not None or execs is None or attempt == EXIT_FILL_READS - 1:
            return price
        await asyncio.sleep(EXIT_FILL_PAUSE)
    return None


async def read_order_realized(
    executions, order_id, shares: float, reads: int = 3, pause: float = 1.0
) -> float | None:
    """``order_realized`` from ``await executions()`` (the client's), read again ``pause``
    seconds later, at most ``reads`` times, only while a fill of the order is in without its
    realized P&L (no fill at all, e.g. an unreachable backend, is not waited for)."""
    for attempt in range(reads):
        execs = await executions() or []
        net = order_realized(execs, order_id, shares)
        mine = any(str(e.get("orderId")) == str(order_id) for e in execs)
        if net is not None or not mine or attempt == reads - 1:
            return net
        await asyncio.sleep(pause)
    return None
