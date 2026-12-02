"""IB numbers as the platform computes with them: float, or None for "not set".

ib_async 3.0 returns quantities, prices, fills, positions, P&L and bars as ``Decimal`` (None when
unset), and ``Decimal`` doesn't mix with float: ``Decimal(3) * 1.5`` raises TypeError. The
platform's sizing, stop and P&L maths is float, so every IB number is converted where it is read.
"""

from datetime import datetime
from decimal import Decimal

from app.core.market_calendar import NY


def num(value) -> float | None:
    """Decimal / float / int -> float; None, NaN and IB's UNSET_DOUBLE (1.7976931348623157e308)
    -> None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if value != value or abs(value) >= 1e300:  # NaN, UNSET_DOUBLE
            return None
        return float(value)
    except TypeError, ValueError, ArithmeticError:
        return None


def has(value) -> bool:
    """A value arrived: not None (ib_async 3's "not yet") and not NaN (ib_async 2's)."""
    return value is not None and value == value


def bar_time(value):
    """A bar's date in New York time, as ib_async 2 reported it (3 reports UTC); a daily bar's
    plain date stays as it is."""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(NY)
    return value


def qty(value) -> float:
    """A quantity or position: like ``num``, 0.0 when unset."""
    return num(value) or 0.0


__all__ = ["Decimal", "bar_time", "has", "num", "qty"]
