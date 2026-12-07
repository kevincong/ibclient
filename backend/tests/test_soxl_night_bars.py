"""soxl_soxs reads its regime from 04:00-20:00 bars only: the exchanges' night session (bars from 21:00 since
2026-12-06) is no signal, so at night the regime is unknown (no entries, no regime exits) and the night doesn't
bend the day's EMAs. SOXL_NIGHT_BARS=1 keeps the night bars (the behaviour of 12-06)."""

import asyncio
from datetime import datetime, timedelta

import soxl_soxs_momentum_algo as sx

from app.core.market_calendar import NY


class Backend:
    def __init__(self, bars):
        self.bars = bars

    async def history(self, symbol, bar_size, duration, use_rth=True):
        return self.bars


def bars(start: datetime, closes):
    return [{"date": str(start + timedelta(minutes=i)), "close": c} for i, c in enumerate(closes)]


def signal(now, rows, monkeypatch, night=False):
    monkeypatch.setattr(sx, "now_ny", lambda: now)
    monkeypatch.setattr(sx, "SIGNAL_NIGHT_BARS", night)
    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend = Backend(rows)
    return asyncio.run(algo._signal(None))


UP = [100 + 0.4 * i for i in range(40)]  # a strong uptrend: BULL


def test_at_night_the_regime_is_unknown_even_with_fresh_night_bars(monkeypatch):
    now = datetime(2026, 12, 7, 22, 0, tzinfo=NY)
    day = bars(datetime(2026, 12, 7, 19, 20, tzinfo=NY), UP)  # 19:20-19:59
    night = bars(
        datetime(2026, 12, 7, 21, 0, tzinfo=NY), [116 + 0.4 * i for i in range(60)]
    )  # 21:00-21:59, rising
    assert signal(now, day + night, monkeypatch) is None
    assert signal(now, day + night, monkeypatch, night=True) == "BULL"  # the 12-06 behaviour


def test_night_bars_dont_change_the_days_signal(monkeypatch):
    now = datetime(2026, 12, 8, 4, 25, tzinfo=NY)
    eve = bars(datetime(2026, 12, 7, 19, 30, tzinfo=NY), [100.0] * 30)  # 19:30-19:59, flat
    night = bars(
        datetime(2026, 12, 8, 3, 20, tzinfo=NY), [140.0] * 40
    )  # 03:20-03:59, a night spike
    morning = bars(
        datetime(2026, 12, 8, 4, 0, tzinfo=NY), [100 + 0.4 * i for i in range(25)]
    )  # 04:00-04:24
    with_night = signal(now, eve + night + morning, monkeypatch)
    assert with_night == signal(now, eve + morning, monkeypatch) == "BULL"
    assert signal(now, eve + night + morning, monkeypatch, night=True) != "BULL"


def test_bars_from_20_00_are_night_bars_too(monkeypatch):
    """20:00-21:00 (the exchanges' pause; IBKR's early session) is outside the regime's window as well."""
    now = datetime(2026, 12, 7, 21, 3, tzinfo=NY)
    day = bars(datetime(2026, 12, 7, 19, 20, tzinfo=NY), UP)  # 19:20-19:59
    late = bars(
        datetime(2026, 12, 7, 20, 0, tzinfo=NY), [116 + 0.4 * i for i in range(63)]
    )  # 20:00-21:02
    assert signal(now, day + late, monkeypatch) is None


def test_night_bars_are_off_unless_asked_for():
    import os

    assert "SOXL_NIGHT_BARS" not in os.environ
    assert sx.SIGNAL_NIGHT_BARS is False
