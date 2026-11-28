"""dm / rsi start banners print today's decide window, shifted on an early-close day."""

from datetime import datetime
from zoneinfo import ZoneInfo

import etf_dual_momentum_algo as dm
import rsi_pullback_algo as rsi

NY = ZoneInfo("America/New_York")
NORMAL = datetime(2026, 11, 30, 10, 0, tzinfo=NY)
EARLY = datetime(2026, 11, 27, 10, 0, tzinfo=NY)  # day after Thanksgiving, closes 13:00


def test_normal_day_windows():
    assert dm.decide_window_label(NORMAL) == "15:40-15:55"
    assert rsi.decide_window_label(NORMAL) == "15:50-15:57"


def test_early_close_day_shifts_the_windows():
    assert dm.decide_window_label(EARLY) == "12:40-12:55"
    assert rsi.decide_window_label(EARLY) == "12:50-12:57"
