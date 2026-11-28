"""Realized P&L from the broker's fills (``/orders/executions``).

An algo's own running estimate of what it made (exit at the last position
price it saw, no fees) drifts from the truth: ``/positions/`` prices lag and
every round trip pays two commissions. IB puts the real figure, after fees,
on each closing fill (``realizedPNL``), and the backtester's broker does the
same, so a daily loss limit read from fills is the same number in both.
"""

from datetime import datetime

from app.core.order_tags import algo_key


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
