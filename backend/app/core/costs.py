"""Trading costs, shared by the backend and the algos (pure Python).

IBKR Pro fixed pricing per order: $0.005 a share, $1 minimum, at most 1% of
the trade's value. The break-even stop is where a stop-out nets >= 0 after
every cost: both commissions, half the quoted spread paid on the exit, and a
little slippage (user rule, 2026-11-25: break-even includes all costs, never
just the entry price).
"""

import math

FEE_PER_SHARE = 0.005
FEE_MIN = 1.0
FEE_MAX_PCT = 0.01
BREAKEVEN_SLIPPAGE_BPS = 2.0  # a stop fills a little past its quote


def commission(shares: float, price: float | None = None) -> float:
    """One order's IBKR Pro fixed commission (the 1% cap only when ``price``
    is known)."""
    fee = max(FEE_MIN, FEE_PER_SHARE * abs(shares))
    if price:
        fee = min(fee, FEE_MAX_PCT * abs(shares) * price)
    return fee


def half_spread(quote: dict | None) -> float:
    """Half the quoted bid/ask spread in $, or 0 when either side is missing."""
    bid, ask = (quote or {}).get("bid"), (quote or {}).get("ask")
    return (ask - bid) / 2 if bid and ask and ask > bid else 0.0


def breakeven_stop(
    entry: float,
    side: int,
    shares: int,
    spread_half: float = 0.0,
    slippage_bps: float = BREAKEVEN_SLIPPAGE_BPS,
) -> float:
    """Stop price at which closing ``shares`` (long ``side`` = 1, short -1)
    entered at ``entry`` nets >= 0 after both commissions, the exit's
    half-spread and slippage. Rounded away from the entry to the next tick
    ($0.01, or $0.0001 under $1), so rounding never eats into it."""
    if shares <= 0 or entry <= 0:
        return entry
    fees = 2 * commission(shares, entry)  # entry and exit, at about the same price
    cost = fees / shares + max(spread_half, 0.0) + entry * slippage_bps / 1e4
    raw = entry + side * cost
    tick = 0.01 if raw >= 1 else 0.0001
    steps = raw / tick
    steps = math.ceil(steps - 1e-9) if side > 0 else math.floor(steps + 1e-9)
    return round(steps * tick, 4)
