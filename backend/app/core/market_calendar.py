"""US equity session clock: RTH / extended / overnight / closed.

Pure Python (no IB imports) so both the backend and the standalone algos
(via ``algo/utils``) share one definition, including exchange holidays and
1 pm early closes. The tables are hardcoded from the NYSE calendar; extend
them each year. 2015-2025 are listed too, so backtests and judges on historical bars see the
holidays and 13:00 closes those years had (taken from the regular-session 1-min bars, SPY
2015-2024 and TLT 2025, and checked against NYSE's holiday rules).
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.core import clock

NY = ZoneInfo("America/New_York")

RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)
EXT_PRE_OPEN = time(4, 0)
EXT_POST_CLOSE = time(20, 0)
EARLY_EXT_POST_CLOSE = time(17, 0)

# NYSE full-day closures (two special ones: national days of mourning, 2018-12-05 and 2025-01-09).
HOLIDAYS = frozenset(
    {
        # 2015
        date(2015, 1, 1),
        date(2015, 1, 19),
        date(2015, 2, 16),
        date(2015, 4, 3),
        date(2015, 5, 25),
        date(2015, 7, 3),
        date(2015, 9, 7),
        date(2015, 11, 26),
        date(2015, 12, 25),
        # 2016
        date(2016, 1, 1),
        date(2016, 1, 18),
        date(2016, 2, 15),
        date(2016, 3, 25),
        date(2016, 5, 30),
        date(2016, 7, 4),
        date(2016, 9, 5),
        date(2016, 11, 24),
        date(2016, 12, 26),
        # 2017
        date(2017, 1, 2),
        date(2017, 1, 16),
        date(2017, 2, 20),
        date(2017, 4, 14),
        date(2017, 5, 29),
        date(2017, 7, 4),
        date(2017, 9, 4),
        date(2017, 11, 23),
        date(2017, 12, 25),
        # 2018
        date(2018, 1, 1),
        date(2018, 1, 15),
        date(2018, 2, 19),
        date(2018, 3, 30),
        date(2018, 5, 28),
        date(2018, 7, 4),
        date(2018, 9, 3),
        date(2018, 11, 22),
        date(2018, 12, 5),  # national day of mourning (G. H. W. Bush)
        date(2018, 12, 25),
        # 2019
        date(2019, 1, 1),
        date(2019, 1, 21),
        date(2019, 2, 18),
        date(2019, 4, 19),
        date(2019, 5, 27),
        date(2019, 7, 4),
        date(2019, 9, 2),
        date(2019, 11, 28),
        date(2019, 12, 25),
        # 2020
        date(2020, 1, 1),
        date(2020, 1, 20),
        date(2020, 2, 17),
        date(2020, 4, 10),
        date(2020, 5, 25),
        date(2020, 7, 3),
        date(2020, 9, 7),
        date(2020, 11, 26),
        date(2020, 12, 25),
        # 2021
        date(2021, 1, 1),
        date(2021, 1, 18),
        date(2021, 2, 15),
        date(2021, 4, 2),
        date(2021, 5, 31),
        date(2021, 7, 5),
        date(2021, 9, 6),
        date(2021, 11, 25),
        date(2021, 12, 24),
        # 2022
        date(2022, 1, 17),
        date(2022, 2, 21),
        date(2022, 4, 15),
        date(2022, 5, 30),
        date(2022, 6, 20),
        date(2022, 7, 4),
        date(2022, 9, 5),
        date(2022, 11, 24),
        date(2022, 12, 26),
        # 2023
        date(2023, 1, 2),
        date(2023, 1, 16),
        date(2023, 2, 20),
        date(2023, 4, 7),
        date(2023, 5, 29),
        date(2023, 6, 19),
        date(2023, 7, 4),
        date(2023, 9, 4),
        date(2023, 11, 23),
        date(2023, 12, 25),
        # 2024
        date(2024, 1, 1),
        date(2024, 1, 15),
        date(2024, 2, 19),
        date(2024, 3, 29),
        date(2024, 5, 27),
        date(2024, 6, 19),
        date(2024, 7, 4),
        date(2024, 9, 2),
        date(2024, 11, 28),
        date(2024, 12, 25),
        # 2025
        date(2025, 1, 1),
        date(2025, 1, 9),  # national day of mourning (J. Carter)
        date(2025, 1, 20),
        date(2025, 2, 17),
        date(2025, 4, 18),
        date(2025, 5, 26),
        date(2025, 6, 19),
        date(2025, 7, 4),
        date(2025, 9, 1),
        date(2025, 11, 27),
        date(2025, 12, 25),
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
        # 2028 (NYSE's published list; New Year's Day falls on a Saturday and isn't observed)
        date(2028, 1, 17),
        date(2028, 2, 21),
        date(2028, 4, 14),
        date(2028, 5, 29),
        date(2028, 6, 19),
        date(2028, 7, 4),
        date(2028, 9, 4),
        date(2028, 11, 23),
        date(2028, 12, 25),
    }
)

# NYSE 1:00 pm early closes (extended hours end 5:00 pm).
EARLY_CLOSES = frozenset(
    {
        # 2015
        date(2015, 11, 27),
        date(2015, 12, 24),
        # 2016
        date(2016, 11, 25),
        # 2017
        date(2017, 7, 3),
        date(2017, 11, 24),
        # 2018
        date(2018, 7, 3),
        date(2018, 11, 23),
        date(2018, 12, 24),
        # 2019
        date(2019, 7, 3),
        date(2019, 11, 29),
        date(2019, 12, 24),
        # 2020
        date(2020, 11, 27),
        date(2020, 12, 24),
        # 2021
        date(2021, 11, 26),
        # 2022
        date(2022, 11, 25),
        # 2023
        date(2023, 7, 3),
        date(2023, 11, 24),
        # 2024
        date(2024, 7, 3),
        date(2024, 11, 29),
        date(2024, 12, 24),
        # 2025
        date(2025, 7, 3),
        date(2025, 11, 28),
        date(2025, 12, 24),
        # 2026
        date(2026, 11, 27),
        date(2026, 12, 24),
        date(2027, 11, 26),
        date(2028, 7, 3),
        date(2028, 11, 24),
        # no 2028 Christmas Eve early close: Dec 24 is a Sunday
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


def session_end(now: datetime) -> datetime | None:
    """When the session ``now`` is in ends (None when CLOSED): today's real
    close for RTH (13:00 on early-close days), 9:30 for pre-market, the
    extended-hours close (20:00, or 17:00 on early-close days) for
    after-hours, and 4:00 of its trading day for overnight."""
    name = session(now)
    d, t = now.date(), now.time()
    if name == "RTH":
        return datetime.combine(d, rth_close(d), NY)
    if name == "EXT":
        if t < RTH_OPEN:
            return datetime.combine(d, RTH_OPEN, NY)
        post = EARLY_EXT_POST_CLOSE if d in EARLY_CLOSES else EXT_POST_CLOSE
        return datetime.combine(d, post, NY)
    if name == "OVERNIGHT":
        day = d + timedelta(days=1) if t >= EXT_POST_CLOSE else d
        return datetime.combine(day, EXT_PRE_OPEN, NY)
    return None


def close_shifted(t: time, now: datetime) -> time:
    """A clock time written for a normal 16:00 close, moved by as much as
    today's close moves: on a 13:00 early close, 15:55 becomes 12:55. For
    times measured from the close (flatten, late entry cutoffs) only."""
    d = now.date()
    shift = datetime.combine(d, RTH_CLOSE) - datetime.combine(d, rth_close(d))
    return (datetime.combine(d, t) - shift).time()


def is_rth(now: datetime) -> bool:
    return session(now) == "RTH"


def now_ny() -> datetime:
    return clock.now(NY)
