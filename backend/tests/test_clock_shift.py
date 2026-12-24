"""TEST_CLOCK_SHIFT_DAYS (conftest.py): the weekly clock-ahead CI run must really run ahead."""

import time

import pytest

from app.core import clock
from app.core.market_calendar import HOLIDAYS, now_ny
from conftest import CLOCK_SHIFT_DAYS, clock_ahead


@pytest.mark.skipif(not CLOCK_SHIFT_DAYS, reason="runs only with TEST_CLOCK_SHIFT_DAYS set")
def test_the_clock_runs_ahead_by_the_shift():
    ahead = now_ny().timestamp() - time.time()
    assert ahead == pytest.approx(CLOCK_SHIFT_DAYS * 86400, abs=60)


def test_a_clock_moved_ahead_is_not_a_simulated_one(monkeypatch):
    """Taken for a backtest's clock, it failed the agents' tests in the weekly run only."""
    clock_ahead(monkeypatch, 45)
    assert now_ny().timestamp() - time.time() == pytest.approx(45 * 86400, abs=60)
    assert not clock.simulated()


def test_the_market_calendar_lists_this_years_holidays():
    """NYSE holidays are listed by hand per year: under the weekly clock-ahead run this fails ~6 weeks
    before a year the table doesn't cover starts (every weekday would read as a trading day)."""
    assert now_ny().year in {d.year for d in HOLIDAYS}


def test_the_clock_is_real_without_a_shift():
    if not CLOCK_SHIFT_DAYS:
        assert abs(now_ny().timestamp() - time.time()) < 60
