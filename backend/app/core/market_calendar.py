"""US equity session clock: RTH / extended / overnight / closed.

Pure Python (no IB imports) so both the backend and the standalone algos
(via ``algo_common``) share one definition, including exchange holidays and
1 pm early closes. The tables are hardcoded from the NYSE calendar; extend
them each year.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)
EXT_PRE_OPEN = time(4, 0)
EXT_POST_CLOSE = time(20, 0)
EARLY_EXT_POST_CLOSE = time(17, 0)

# NYSE full-day closures.
HOLIDAYS = frozenset(
    {
        # 2026
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 4, 3),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 25),
        # 2027
        date(2027, 1, 1),
        date(2027, 1, 18),
        date(2027, 2, 15),
        date(2027, 3, 26),
        date(2027, 5, 31),
        date(2027, 6, 18),
        date(2027, 7, 5),
        date(2027, 9, 6),
        date(2027, 11, 25),
        date(2027, 12, 24),
    }
)

# NYSE 1:00 pm early closes (extended hours end 5:00 pm).
EARLY_CLOSES = frozenset(
    {
        date(2026, 11, 27),
        date(2026, 12, 24),
        date(2027, 11, 26),
    }
)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS


def rth_close(d: date) -> time:
    """Regular-session close for a trading day (13:00 on early-close days)."""
    return EARLY_CLOSE if d in EARLY_CLOSES else RTH_CLOSE


def session(now: datetime) -> str:
    """RTH | EXT | OVERNIGHT | CLOSED for a US-Eastern ``now``.

    The 20:00-04:00 overnight session belongs to the *next* calendar day's
    trading session, so Friday night, Saturday, Sunday before 20:00 and the
    night before a holiday are all CLOSED.
    """
    d, t = now.date(), now.time()
    if t >= EXT_POST_CLOSE:
        return "OVERNIGHT" if is_trading_day(d + timedelta(days=1)) else "CLOSED"
    if not is_trading_day(d):
        return "CLOSED"
    if t < EXT_PRE_OPEN:
        return "OVERNIGHT"
    close = rth_close(d)
    if RTH_OPEN <= t < close:
        return "RTH"
    post_close = EARLY_EXT_POST_CLOSE if d in EARLY_CLOSES else EXT_POST_CLOSE
    if t < RTH_OPEN or t < post_close:
        return "EXT"
    return "CLOSED"


def is_rth(now: datetime) -> bool:
    return session(now) == "RTH"


def now_ny() -> datetime:
    return datetime.now(NY)
