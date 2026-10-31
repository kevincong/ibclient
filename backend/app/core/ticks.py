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


def tick_size(price: float) -> float:
    return float(PENNY if price >= 1 else SUB_PENNY)


def round_to_tick(price: float, mode: str = "nearest") -> float:
    """Snap ``price`` to a valid increment. ``down``/``up`` let marketable
    orders round toward more aggressive (sells down, buys up)."""
    # Quantize float noise away first so 100*1.005 (=100.49999999999999)
    # rounds up to 100.50, not 100.51.
    value = Decimal(str(round(price, 8)))
    tick = PENNY if value >= 1 else SUB_PENNY
    return float((value / tick).to_integral_value(_MODES[mode]) * tick)
