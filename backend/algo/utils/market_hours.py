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
    sessions_before,
)
from app.core.orders.routing import overnight_venue

__all__ = [
    "NY",
    "clock",
    "close_shifted",
    "is_rth",
    "is_trading_day",
    "now_ny",
    "order_flags",
    "overnight_venue",
    "session",
    "session_end",
    "sessions_before",
]


def order_flags(session_name: str) -> dict:
    """Limit-order routing fields for a session: RTH plain SMART; extended
    hours SMART with outside_rth; overnight to ``overnight_venue()`` at the moment of the order
    (OVERNIGHT until IBKR discontinues it on 2026-12-06, SMART from then; app/core/orders/routing.py)."""
    if session_name == "RTH":
        return {"outside_rth": False, "tif": "DAY", "exchange": "SMART"}
    if session_name == "EXT":
        return {"outside_rth": True, "tif": "DAY", "exchange": "SMART"}
    return {"outside_rth": True, "tif": "DAY", "exchange": overnight_venue(now_ny())}
