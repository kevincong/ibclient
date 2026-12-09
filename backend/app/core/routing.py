"""Where orders in the overnight session go.

Until 2026-12-06 IBKR's overnight venue is ``OVERNIGHT`` (IBEOS + Blue Ocean, 20:00-03:50 ET,
overnight trading permission needed). IBKR discontinues it on 2026-12-06, when the exchanges
open their 23x5 hours, and rejects any order sent to it from then on: overnight liquidity
(IBEOS, Blue Ocean and the exchanges' night sessions) comes through SMART, for orders with
``outsideRth`` (TWS 10.53 release notes). So the overnight venue is ``OVERNIGHT`` before
``CUTOVER`` and ``SMART`` from it, by the clock at order time: a process running across the
cutover switches without a restart.

From the cutover the exchanges pause 20:00-21:00 ET; that hour (IBKR's "EARLY" session) trades
only on IBEOS and Blue Ocean, and only for orders with ``includeEarly`` (a DAY order with
``outsideRth`` trades 21:00-20:00). ``include_early`` sets it on overnight-session SMART orders
placed in that hour, so they still trade at once as they did on ``OVERNIGHT``.

``IB_OVERNIGHT_VENUE`` (environment or the repo-root .env) pins the venue either way, and
``IB_INCLUDE_EARLY=0`` turns the EARLY flag off, if IBKR handles either differently: read once
at import, so restart the backend and the algos after changing them.
"""

import os
from datetime import datetime, time
from pathlib import Path

from app.core.market_calendar import NY, now_ny, session

VENUES = ("OVERNIGHT", "SMART")
# IBKR discontinues the OVERNIGHT venue on this day (the exchanges' 23x5 start, Sunday).
CUTOVER = datetime(2026, 12, 6, tzinfo=NY)
EARLY_START, EARLY_END = time(20, 0), time(21, 0)
# TWS / IB Gateway 10.53's API server version, the first with Order.includeEarly: on an older one
# ib_async refuses an order that sets it (ValueError, nothing sent), so every overnight order placed
# 20:00-21:00 would fail. /health reports the connected version; scripts/preflight.py checks it.
EARLY_SESSION_SERVER_VERSION = 228


def _setting(name: str) -> str | None:
    value = os.environ.get(name)
    if not value:
        env = Path(__file__).resolve().parents[3] / ".env"
        try:
            for line in env.read_text().splitlines():
                key, _, val = line.partition("=")
                if key.strip() == name:
                    value = val.split("#")[0].strip().strip("\"'")
        except OSError:
            pass
    return value or None


def _venue() -> str | None:
    """The pinned overnight venue, or None to follow the cutover."""
    value = _setting("IB_OVERNIGHT_VENUE")
    if value is None:
        return None
    value = value.upper()
    if value not in VENUES:
        raise ValueError(f"IB_OVERNIGHT_VENUE must be one of {VENUES}, not {value!r}")
    return value


PINNED_VENUE = _venue()
EARLY_ENABLED = (_setting("IB_INCLUDE_EARLY") or "1").strip() not in ("0", "false", "no", "off")


def overnight_venue(now: datetime | None = None) -> str:
    """The exchange for an overnight-session order placed at ``now``."""
    if PINNED_VENUE:
        return PINNED_VENUE
    return "SMART" if (now or now_ny()) >= CUTOVER else "OVERNIGHT"


def include_early(exchange: str, outside_rth: bool, now: datetime | None = None) -> bool:
    """Whether an order needs IBKR's ``includeEarly`` to trade now: an outside-RTH SMART
    order placed in the overnight session's first hour (20:00-21:00, the exchanges' pause)
    from the cutover on."""
    now = now or now_ny()
    return (
        EARLY_ENABLED
        and outside_rth
        and exchange == "SMART"
        and now >= CUTOVER
        and session(now) == "OVERNIGHT"
        and EARLY_START <= now.time() < EARLY_END
    )
