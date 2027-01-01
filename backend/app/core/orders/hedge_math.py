"""Pure math behind the dashboard's hedge suggestions (``services/orders/hedge_service``):
ATR for a volatility-sized stop, and beta / correlation for a market hedge.

Bars are dicts with ``date`` / ``high`` / ``low`` / ``close`` (the backend's
history rows), oldest first.
"""

import itertools
import math

from app.core.orders import costs

TRADING_DAYS = 252
Z_95 = 1.645  # one-sided 95% normal quantile
MIN_RETURNS = 60  # fewer common daily returns than this: no beta


def atr(bars: list[dict], n: int = 14) -> float | None:
    """Average true range over the last ``n`` bars (simple mean of the true
    ranges; each needs the previous close)."""
    if len(bars) < n + 1:
        return None
    ranges = []
    for prev, bar in zip(bars[-n - 1 : -1], bars[-n:], strict=True):
        pc = float(prev["close"])
        ranges.append(
            max(
                float(bar["high"]) - float(bar["low"]),
                abs(float(bar["high"]) - pc),
                abs(float(bar["low"]) - pc),
            )
        )
    return sum(ranges) / n


def _closes(bars: list[dict]) -> dict[str, float]:
    return {str(b["date"])[:10]: float(b["close"]) for b in bars if b.get("close")}


def aligned_returns(a: list[dict], b: list[dict]) -> tuple[list[float], list[float]]:
    """Daily log returns of ``a`` and ``b`` over the dates both have, each
    return between consecutive common dates (a missing day in either is
    skipped, not filled)."""
    ca, cb = _closes(a), _closes(b)
    days = sorted(set(ca) & set(cb))
    ra, rb = [], []
    for d0, d1 in itertools.pairwise(days):
        if ca[d0] > 0 and cb[d0] > 0 and ca[d1] > 0 and cb[d1] > 0:
            ra.append(math.log(ca[d1] / ca[d0]))
            rb.append(math.log(cb[d1] / cb[d0]))
    return ra, rb


def beta_corr(y: list[float], x: list[float]) -> tuple[float, float] | None:
    """OLS beta of ``y`` on ``x`` and their correlation; None with fewer than
    ``MIN_RETURNS`` points or a flat series."""
    n = len(y)
    if n < MIN_RETURNS or n != len(x):
        return None
    my, mx = sum(y) / n, sum(x) / n
    sxy = sum((a - my) * (b - mx) for a, b in zip(y, x, strict=True))
    sxx = sum((b - mx) ** 2 for b in x)
    syy = sum((a - my) ** 2 for a in y)
    if sxx <= 0 or syy <= 0:
        return None
    return sxy / sxx, sxy / math.sqrt(sxx * syy)


def annual_vol(r: list[float]) -> float | None:
    n = len(r)
    if n < 2:
        return None
    m = sum(r) / n
    return math.sqrt(sum((x - m) ** 2 for x in r) / (n - 1) * TRADING_DAYS)


def commission(shares: float) -> float:
    """IBKR Pro fixed: $0.005 a share, $1 minimum, per order."""
    return costs.commission(shares)


def beta_hedge(quantity: float, price: float, beta: float, etf_price: float) -> int:
    """Shares of the hedge ETF (signed, opposite to the position) whose dollar
    move offsets the position's market move: -beta x value / ETF price."""
    if etf_price <= 0:
        return 0
    return -round(beta * quantity * price / etf_price)


def var95(value: float, vol: float) -> float:
    """One-day 95% loss of a position worth ``value`` with annual vol ``vol``."""
    return Z_95 * abs(value) * vol / math.sqrt(TRADING_DAYS)
