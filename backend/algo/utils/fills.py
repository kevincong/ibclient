"""Realized P&L from the broker's fills (``/orders/executions``).

An algo's own running estimate of what it made (exit at the last position
price it saw, no fees) drifts from the truth: ``/positions/`` prices lag and
every round trip pays two commissions. IB puts the real figure, after fees,
on each closing fill (``realizedPNL``), and the backtester's broker does the
same, so a daily loss limit read from fills is the same number in both.
"""

from datetime import datetime

from app.core.order_tags import algo_key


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
