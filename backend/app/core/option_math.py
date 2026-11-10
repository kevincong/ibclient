"""Option pricing and strategy risk math (pure Python, no IB imports).

- Black-Scholes price / delta / greeks for European options on a
  non-dividend-paying underlying (good enough to rank strikes and fill in a
  delta when IB sends no model greeks; IB's own greeks are preferred).
- ``implied_vol``: bisection on the Black-Scholes price.
- ``risk_profile``: profit/loss of a multi-leg position at the earliest leg
  expiry. Legs expiring then are worth their intrinsic value; later legs
  (calendars) are valued with Black-Scholes at their own implied volatility,
  so one function covers verticals, condors, straddles and calendars.
  Stock legs (``right="S"``, e.g. the shares under a covered call) are
  valued at the underlying price. Reports max profit / max loss (None =
  unbounded or not defined by the earliest expiry), breakevens, an
  approximate probability of profit under a lognormal at ``vol``, and the
  P/L ``curve`` (``[price, dollars]`` points) for a payoff diagram.
- ``uncovered_calls``: whether a set of positions is short calls that no
  long call (expiring no earlier) or long stock covers — unlimited risk.
"""

import math
from dataclasses import dataclass

RISK_FREE_RATE = 0.04
# Grid used for the P/L curve: from 0 to this multiple of the highest
# reference price (spot or strike), plus every strike as an exact knot.
GRID_UPPER = 3.0
GRID_POINTS = 600
# Payoff-diagram curve: from 80% of the lowest to 120% of the highest of spot
# and the strikes.
CURVE_MARGIN = (0.8, 1.2)
CURVE_POINTS = 60


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def intrinsic(spot: float, strike: float, right: str) -> float:
    if right == "S":  # a stock leg is worth the underlying itself
        return spot
    return max(0.0, spot - strike) if right == "C" else max(0.0, strike - spot)


def _d1_d2(spot, strike, t, vol, r):
    sqrt_t = math.sqrt(t)
    d1 = (math.log(spot / strike) + (r + 0.5 * vol * vol) * t) / (vol * sqrt_t)
    return d1, d1 - vol * sqrt_t


def bs_price(
    spot: float, strike: float, t: float, vol: float, right: str, r: float = RISK_FREE_RATE
) -> float:
    """Black-Scholes premium per share. ``t`` in years; at or past expiry
    (or with no volatility) it is the intrinsic value."""
    if right == "S":
        return spot
    if t <= 0 or vol <= 0 or spot <= 0:
        return intrinsic(spot, strike, right)
    d1, d2 = _d1_d2(spot, strike, t, vol, r)
    disc = strike * math.exp(-r * t)
    if right == "C":
        return spot * _norm_cdf(d1) - disc * _norm_cdf(d2)
    return disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def bs_greeks(
    spot: float, strike: float, t: float, vol: float, right: str, r: float = RISK_FREE_RATE
) -> dict:
    """Delta, gamma, theta (per calendar day) and vega (per 1 vol point)."""
    if t <= 0 or vol <= 0 or spot <= 0:
        itm = intrinsic(spot, strike, right) > 0
        delta = (1.0 if right == "C" else -1.0) if itm else 0.0
        return {"delta": delta, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    d1, d2 = _d1_d2(spot, strike, t, vol, r)
    sqrt_t = math.sqrt(t)
    pdf = _norm_pdf(d1)
    disc = strike * math.exp(-r * t)
    if right == "C":
        delta = _norm_cdf(d1)
        theta = -spot * pdf * vol / (2 * sqrt_t) - r * disc * _norm_cdf(d2)
    else:
        delta = _norm_cdf(d1) - 1.0
        theta = -spot * pdf * vol / (2 * sqrt_t) + r * disc * _norm_cdf(-d2)
    return {
        "delta": delta,
        "gamma": pdf / (spot * vol * sqrt_t),
        "theta": theta / 365.0,
        "vega": spot * pdf * sqrt_t / 100.0,
    }


def bs_delta(spot, strike, t, vol, right, r: float = RISK_FREE_RATE) -> float:
    return bs_greeks(spot, strike, t, vol, right, r)["delta"]


def implied_vol(
    price: float, spot: float, strike: float, t: float, right: str, r: float = RISK_FREE_RATE
) -> float | None:
    """Volatility that reproduces ``price``; None when the price is outside
    the no-arbitrage range (below intrinsic, or at/after expiry)."""
    if t <= 0 or price <= 0 or spot <= 0:
        return None
    floor = max(0.0, intrinsic(spot, strike * math.exp(-r * t), right))
    if price <= floor + 1e-9:
        return None
    lo, hi = 1e-4, 5.0
    if bs_price(spot, strike, t, hi, right, r) < price:
        return None
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        if bs_price(spot, strike, t, mid, right, r) < price:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-6:
            break
    return 0.5 * (lo + hi)


@dataclass
class Leg:
    """One leg. ``qty`` is signed: +ratio long, -ratio short. ``price`` is
    the premium per share paid (long) or received (short), always positive.
    ``t`` is years to this leg's expiry; ``iv`` is used only to value legs
    that outlive the earliest expiry (calendars). ``right="S"`` is stock: one
    unit = one contract's worth of shares (the multiplier), ``price`` its
    cost per share, ``strike`` and ``t`` unused."""

    right: str
    strike: float
    qty: int
    price: float
    t: float
    iv: float | None = None


def net_premium(legs: list[Leg]) -> float:
    """Per-share cost of opening the position: positive = debit paid,
    negative = credit received."""
    return sum(leg.qty * leg.price for leg in legs)


def uncovered_calls(legs: list[tuple[str, float, float]]) -> bool:
    """True if short calls are left uncovered at some point in time.

    ``legs`` are ``(right, qty, t)``: signed quantities in contracts (stock as
    ``"S"`` in contract units, its ``t`` ignored). A short call is covered by
    long stock or by a long call that is still alive when the short one is,
    i.e. one expiring no earlier. So after each expiry, the calls still
    alive plus the stock must not be net short."""
    stock = sum(q for right, q, _ in legs if right == "S")
    calls = [(q, t) for right, q, t in legs if right == "C"]
    for _, t_cut in calls:
        alive = sum(q for q, t in calls if t >= t_cut - 1e-9)
        if alive + max(stock, 0.0) < -1e-9:
            return True
    return False


def _later_shorts_uncovered(legs: list[Leg], t_eval: float) -> bool:
    """A short option outliving the earliest expiry with fewer longs of the
    same right alive as long: its risk only shows after ``t_eval``."""
    for right in ("C", "P"):
        later = [leg for leg in legs if leg.right == right and leg.t > t_eval + 1e-9]
        if any(leg.qty < 0 for leg in later) and sum(leg.qty for leg in later) < 0:
            return True
    return False


def _value_at(legs: list[Leg], spot: float, t_eval: float, r: float, fallback_vol: float) -> float:
    total = 0.0
    for leg in legs:
        if leg.right == "S":
            total += leg.qty * spot
            continue
        remaining = leg.t - t_eval
        if remaining <= 1e-9:
            value = intrinsic(spot, leg.strike, leg.right)
        else:
            value = bs_price(spot, leg.strike, remaining, leg.iv or fallback_vol, leg.right, r)
        total += leg.qty * value
    return total


def _lognormal_cdf(x: float, spot: float, vol: float, t: float, r: float) -> float:
    if x <= 0:
        return 0.0
    if vol <= 0 or t <= 0:
        return 1.0 if x >= spot else 0.0
    mu = math.log(spot) + (r - 0.5 * vol * vol) * t
    return _norm_cdf((math.log(x) - mu) / (vol * math.sqrt(t)))


def risk_profile(
    legs: list[Leg],
    spot: float,
    vol: float | None = None,
    r: float = RISK_FREE_RATE,
    multiplier: float = 100.0,
) -> dict:
    """P/L at the earliest expiry, per one unit of the position, in dollars
    (premium × ``multiplier``).

    ``max_profit`` / ``max_loss`` are None when unbounded (e.g. a long call
    has no profit cap; a naked short call no loss cap). ``max_loss`` is a
    positive number of dollars at risk. ``pop`` is the lognormal
    probability, at ``vol``, that the position is in profit at that expiry.
    """
    options = [leg for leg in legs if leg.right != "S"]
    if not options:
        raise ValueError("risk_profile needs at least one option leg")
    t_eval = min(leg.t for leg in options)
    fallback_vol = vol or next((leg.iv for leg in options if leg.iv), 0.3)
    debit = net_premium(legs)

    top = GRID_UPPER * max([spot, *(leg.strike for leg in options)])
    grid = {top * i / GRID_POINTS for i in range(GRID_POINTS + 1)}
    grid.update(leg.strike for leg in options)
    xs = sorted(grid)
    pnl = [_value_at(legs, x, t_eval, r, fallback_vol) - debit for x in xs]

    # Past the last strike the payoff is linear: slope = net calls + stock.
    # (A later-expiry call also tends to slope 1, so calendars are covered.)
    tail_slope = sum(leg.qty for leg in legs if leg.right in ("C", "S"))
    max_profit = None if tail_slope > 0 else max(pnl)
    max_loss = None if tail_slope < 0 else -min(pnl)
    # Uncovered shorts that outlive the earliest expiry (a reverse calendar):
    # the worst case comes later than this curve, so it isn't bounded here.
    undefined = _later_shorts_uncovered(options, t_eval) or uncovered_calls(
        [(leg.right, leg.qty, leg.t) for leg in legs]
    )
    if undefined:
        max_loss = None

    breakevens = []
    for i in range(len(xs) - 1):
        x0, y0, x1, y1 = xs[i], pnl[i], xs[i + 1], pnl[i + 1]
        if abs(y0) < 1e-9 and (not breakevens or abs(breakevens[-1] - x0) > 1e-6):
            breakevens.append(x0)
        elif (y0 < 0 < y1) or (y0 > 0 > y1):
            breakevens.append(x0 + (x1 - x0) * (-y0) / (y1 - y0))

    pop = None
    if vol:
        prob = 0.0
        for i in range(len(xs) - 1):
            mid = 0.5 * (xs[i] + xs[i + 1])
            if _value_at(legs, mid, t_eval, r, fallback_vol) - debit > 0:
                prob += _lognormal_cdf(xs[i + 1], spot, vol, t_eval, r) - _lognormal_cdf(
                    xs[i], spot, vol, t_eval, r
                )
        if pnl[-1] > 0:
            prob += 1.0 - _lognormal_cdf(xs[-1], spot, vol, t_eval, r)
        pop = round(min(1.0, max(0.0, prob)), 4)

    def dollars(v):
        return None if v is None else round(v * multiplier, 2)

    # The curve a payoff diagram draws: the region around spot and the
    # strikes, with every strike as an exact knot.
    strikes = [leg.strike for leg in options]
    lo, hi = CURVE_MARGIN[0] * min([spot, *strikes]), CURVE_MARGIN[1] * max([spot, *strikes])
    points = sorted(
        {lo + (hi - lo) * i / CURVE_POINTS for i in range(CURVE_POINTS + 1)}
        | {k for k in strikes if lo <= k <= hi}
    )
    curve = [
        [round(x, 2), dollars(_value_at(legs, x, t_eval, r, fallback_vol) - debit)] for x in points
    ]

    return {
        "net_premium": round(debit, 4),
        "kind": "debit" if debit > 0 else "credit" if debit < 0 else "even",
        "max_profit": dollars(max_profit),
        "max_loss": dollars(max_loss),
        "breakevens": [round(b, 2) for b in breakevens],
        "pop": pop,
        "defined_risk": max_loss is not None,
        "curve": curve,
        "evaluated_at_years": round(t_eval, 5),
    }
