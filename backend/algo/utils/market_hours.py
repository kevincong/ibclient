"""Session calendar and session-dependent order routing for the algos.

The clock and the calendar (holidays, early closes, RTH/EXT/OVERNIGHT) are
``app.core.market_calendar``, shared with the backend; this module re-exports
them next to the limit-order fields each session needs. Algo code reads time
only through ``clock`` / ``now_ny`` so the backtester can drive it.
"""

from app.core import clock
from app.core.market_calendar import (
    NY,
    close_shifted,
    is_rth,
    is_trading_day,
    now_ny,
    session,
    session_end,
)

__all__ = [
    "NY",
    "OVERNIGHT_VENUE",
    "clock",
    "close_shifted",
    "is_rth",
    "is_trading_day",
    "now_ny",
    "order_flags",
    "session",
    "session_end",
]

# IBKR's overnight session venue (20:00-04:00 ET); requires overnight permission.
OVERNIGHT_VENUE = "OVERNIGHT"


def order_flags(session_name: str) -> dict:
    """Limit-order routing fields for a session: RTH plain SMART; extended
    hours SMART with outside_rth; overnight routed to the OVERNIGHT venue."""
    if session_name == "RTH":
        return {"outside_rth": False, "tif": "DAY", "exchange": "SMART"}
    if session_name == "EXT":
        return {"outside_rth": True, "tif": "DAY", "exchange": "SMART"}
    return {"outside_rth": True, "tif": "DAY", "exchange": OVERNIGHT_VENUE}
