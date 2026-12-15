"""NYSE 2028 (published list): the clock-ahead workflow would fail ~45 days before an unlisted year starts."""

from datetime import date, datetime, time

from app.core import market_calendar as mc


def test_2028_holidays_and_early_closes():
    for d in (date(2028, 1, 17), date(2028, 4, 14), date(2028, 6, 19), date(2028, 7, 4), date(2028, 11, 23),
              date(2028, 12, 25)):  # fmt: skip
        assert not mc.is_trading_day(d), d
    assert mc.is_trading_day(
        date(2027, 12, 31)
    )  # New Year's Day 2028 is a Saturday: not observed on the Friday
    assert mc.rth_close(date(2028, 7, 3)) == mc.rth_close(date(2028, 11, 24)) == time(13, 0)
    assert mc.rth_close(date(2028, 12, 22)) == time(
        16, 0
    )  # Christmas Eve is a Sunday: no early close


def test_every_listed_holiday_and_early_close_is_a_weekday_and_years_are_complete():
    for d in mc.HOLIDAYS | mc.EARLY_CLOSES:
        assert d.weekday() < 5, d
    assert not mc.HOLIDAYS & mc.EARLY_CLOSES
    special = {date(2018, 12, 5), date(2025, 1, 9)}  # national days of mourning
    regular = mc.HOLIDAYS - special
    by_year = {y: sum(d.year == y for d in regular) for y in {d.year for d in regular}}
    assert all(9 <= n <= 10 for n in by_year.values()), (
        by_year
    )  # 9 when New Year's Day falls on a Saturday, 10 with Juneteenth (from 2022)


def test_the_session_on_the_2028_early_close():
    ny = mc.NY
    assert mc.session(datetime(2028, 7, 3, 12, 0, tzinfo=ny)) == "RTH"
    assert mc.session(datetime(2028, 7, 3, 13, 30, tzinfo=ny)) == "EXT"
    assert mc.session(datetime(2028, 7, 4, 12, 0, tzinfo=ny)) == "CLOSED"
