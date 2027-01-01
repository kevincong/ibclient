"""US equity minimum price increments (SEC Rule 612).

Orders priced off a sub-penny increment are rejected (or warned and
adjusted) by IBKR: prices at or above $1.00 trade in $0.01 steps, below $1.00
in $0.0001 steps. Every price the backend sends goes through
``round_to_tick`` so clients may compute raw prices (e.g. ``ask * 1.001``).
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

PENNY = Decimal("0.01")
SUB_PENNY = Decimal("0.0001")
_MODES = {"nearest": ROUND_HALF_UP, "down": ROUND_FLOOR, "up": ROUND_CEILING}


def round_to_tick(price: float, mode: str = "nearest") -> float:
    """Snap ``price`` to a valid increment. ``down``/``up`` let marketable
    orders round toward more aggressive (sells down, buys up)."""
    # Quantize float noise away first so 100*1.005 (=100.49999999999999)
    # rounds up to 100.50, not 100.51.
    value = Decimal(str(round(price, 8)))
    tick = PENNY if value >= 1 else SUB_PENNY
    return float((value / tick).to_integral_value(_MODES[mode]) * tick)


# US equity options: penny-pilot classes trade $0.01 below $3 and $0.05 above;
# the rest $0.05 / $0.10. Used when IB's market rule for a contract is unknown:
# multiples of these steps are valid under either program.
OPTION_FALLBACK_INCREMENTS = ((0.0, 0.05), (3.0, 0.10))


def round_to_increments(
    price: float, increments, mode: str = "nearest", floor_tick: bool = False
) -> float:
    """Snap ``price`` to an IB market-rule ladder: ``increments`` is a list of
    ``(lowEdge, increment)`` pairs (IB ``PriceIncrement``s), each increment
    applying from its low edge up. Negative prices (combo credits) are
    rounded by magnitude, so ``mode`` stays relative to the signed value.
    ``floor_tick`` keeps a positive price at least one tick (never $0)."""
    ladder = sorted((float(lo), float(inc)) for lo, inc in increments) or [(0.0, 0.01)]
    sign = -1 if price < 0 else 1
    value = Decimal(str(round(abs(price), 8)))
    step = next(
        (Decimal(str(inc)) for lo, inc in reversed(ladder) if value >= Decimal(str(lo))),
        Decimal(str(ladder[0][1])),
    )
    # Rounding a negative value "up" means toward zero in magnitude.
    if sign < 0 and mode in ("up", "down"):
        mode = "down" if mode == "up" else "up"
    snapped = (value / step).to_integral_value(_MODES[mode]) * step
    if floor_tick and snapped <= 0:
        snapped = step
    return sign * float(snapped)
