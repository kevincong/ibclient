"""NYSE 2015-2025 in the session calendar: backtests and judges on historical bars read it (runner, broker,
scans, tickcheck, close-shifted windows, research day spans), and before these years were listed every
holiday counted as a trading day and every early close ran to 16:00."""

from datetime import date, time, timedelta

from app.core import market_calendar as mc


def _trading_days(start: date, end: date) -> int:
    n, d = 0, start
    while d <= end:
        n += mc.is_trading_day(d)
        d += timedelta(days=1)
    return n


def test_historical_holidays_and_special_closures():
    for d in (date(2015, 4, 3), date(2018, 12, 5), date(2021, 12, 24), date(2022, 6, 20), date(2025, 1, 9),
              date(2025, 11, 27)):  # fmt: skip
        assert not mc.is_trading_day(d), d
    # New Year's Day 2022 fell on a Saturday: not observed on the Friday
    assert mc.is_trading_day(date(2021, 12, 31))
    # Juneteenth is a holiday from 2022 only
    assert mc.is_trading_day(date(2021, 6, 18))


def test_historical_early_closes():
    for d in (
        date(2015, 11, 27),
        date(2018, 12, 24),
        date(2019, 7, 3),
        date(2024, 11, 29),
        date(2025, 12, 24),
    ):
        assert mc.rth_close(d) == time(13, 0), d
    # July 4th 2016 was a Monday: no early close on Friday the 1st
    assert mc.rth_close(date(2016, 7, 1)) == time(16, 0)


def test_trading_day_counts_match_the_bars():
    # the regular-session 1-min bars IB served: SPY 2015-2024 (2,516 days), TLT 2023-12-04..2026-12-14 (760)
    assert _trading_days(date(2015, 1, 1), date(2024, 12, 31)) == 2516
    assert _trading_days(date(2023, 12, 4), date(2026, 12, 14)) == 760
