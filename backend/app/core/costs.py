"""Trading costs, shared by the backend and the algos (pure Python).

The account's IBKR Pro commission plan is ``IB_PRICING`` (environment or the repo-root
``.env``): ``fixed`` (the default) or ``tiered``.

- Fixed, per order: $0.005 a share, $1 minimum, at most 1% of the trade's value; exchange
  and clearing fees included, no rebates.
- Tiered (the first 300,000 shares a month): $0.0035 a share, $0.35 minimum, at most 1% of
  the trade's value, plus pass-through fees: clearing about $0.0002 a share and the venue's
  fee for taking liquidity (about $0.003 a share) or its rebate for adding it (taken as
  $0.0015, below the usual $0.002, since SMART picks the venue). ``liquidity="remove"``
  (marketable orders, stops) is the default, so a cost estimate errs on the high side.
  Not modelled: the higher venue charges on stocks under $2.50 and auction (MOC / LOC) fees.

Both plans pass through the regulatory fees on sales: the SEC fee (``SEC_FEE_RATE`` of the
sale's value; measured on this account's fills, 2026-11, the SEC resets it each fiscal year)
and FINRA's TAF (waived 2026-10-01..12-31). The break-even stop counts the SEC fee once, on
the round trip's sale.

The break-even stop is where a stop-out nets >= 0 after
every cost: both commissions, half the quoted spread paid on the exit, and a
little slippage (user rule, 2026-11-25: break-even includes all costs, never
just the entry price).
"""

import math
import os
from pathlib import Path

FEE_PER_SHARE = 0.005  # fixed
FEE_MIN = 1.0
FEE_MAX_PCT = 0.01
TIERED_PER_SHARE = 0.0035
TIERED_MIN = 0.35
CLEARING_PER_SHARE = 0.0002  # tiered pass-through
REMOVE_PER_SHARE = 0.003  # tiered: venue fee for taking liquidity
ADD_REBATE_PER_SHARE = 0.0015  # tiered: venue rebate for adding it (conservative)
SEC_FEE_RATE = 20.6e-6  # $ per $ sold: 2.06 cents per $1,000 on the 2026-11 fills
BREAKEVEN_SLIPPAGE_BPS = 2.0  # a stop fills a little past its quote
PLANS = ("fixed", "tiered")


def _plan() -> str:
    value = os.environ.get("IB_PRICING")
    if not value:
        env = Path(__file__).resolve().parents[3] / ".env"
        try:
            for line in env.read_text().splitlines():
                key, _, val = line.partition("=")
                if key.strip() == "IB_PRICING":
                    value = val.split("#")[0].strip().strip("\"'")
        except OSError:
            pass
    value = (value or "fixed").lower()
    if value not in PLANS:
        raise ValueError(f"IB_PRICING must be one of {PLANS}, not {value!r}")
    return value


PLAN = _plan()


def commission(
    shares: float,
    price: float | None = None,
    *,
    plan: str | None = None,
    liquidity: str = "remove",
) -> float:
    """One order's IBKR Pro cost under ``plan`` (default: the account's, ``PLAN``): commission
    plus, on tiered, the pass-through fees for taking (``liquidity="remove"``) or adding
    (``"add"``) liquidity. The 1% cap applies only when ``price`` is known; a rebate never
    takes the total below zero."""
    sh = abs(shares)
    if (plan or PLAN) == "fixed":
        fee = max(FEE_MIN, FEE_PER_SHARE * sh)
        return min(fee, FEE_MAX_PCT * sh * price) if price else fee
    fee = max(TIERED_MIN, TIERED_PER_SHARE * sh)
    if price:
        fee = min(fee, FEE_MAX_PCT * sh * price)
    venue = REMOVE_PER_SHARE if liquidity == "remove" else -ADD_REBATE_PER_SHARE
    return max(0.0, fee + (CLEARING_PER_SHARE + venue) * sh)


def order_cost(fills: list[dict], plan: str | None = None) -> float:
    """What one stock order should cost under ``plan``, from its fills (``shares``, ``price``,
    ``side`` BOT / SLD, ``liquidity`` add / remove / routed as saved with the executions):
    the plan's commission on the order's total shares (minimum and 1% cap per order), on
    tiered the venue fee or rebate per fill (``routed`` and unknown count as taking), plus the
    SEC fee on what was sold."""
    sh = sum(abs(float(f["shares"])) for f in fills)
    value = sum(abs(float(f["shares"])) * float(f.get("price") or 0) for f in fills)
    sold = sum(
        abs(float(f["shares"])) * float(f.get("price") or 0)
        for f in fills
        if f.get("side") == "SLD"
    )
    fee = commission(sh, value / sh if sh and value else None, plan=plan, liquidity="remove")
    if (plan or PLAN) != "fixed":
        added = sum(abs(float(f["shares"])) for f in fills if f.get("liquidity") == "add")
        fee = max(0.0, fee - (REMOVE_PER_SHARE + ADD_REBATE_PER_SHARE) * added)
    return fee + SEC_FEE_RATE * sold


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
    entered at ``entry`` nets >= 0 after both commissions, the SEC fee, the exit's
    half-spread and slippage. Rounded away from the entry to the next tick
    ($0.01, or $0.0001 under $1), so rounding never eats into it."""
    if shares <= 0 or entry <= 0:
        return entry
    fees = 2 * commission(shares, entry)  # entry and exit, at about the same price
    fees += SEC_FEE_RATE * shares * entry  # one of the two is a sale
    cost = fees / shares + max(spread_half, 0.0) + entry * slippage_bps / 1e4
    raw = entry + side * cost
    tick = 0.01 if raw >= 1 else 0.0001
    steps = raw / tick
    steps = math.ceil(steps - 1e-9) if side > 0 else math.floor(steps + 1e-9)
    return round(steps * tick, 4)
