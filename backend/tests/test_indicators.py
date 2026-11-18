"""Unit tests for the shared indicator math in utils.indicators."""

from utils.indicators import ema, rsi


def test_ema_constant_series_is_identity():
    assert ema([5.0] * 20, 9) == 5.0


def test_ema_tracks_recent_values_more_than_old():
    rising = ema([1.0] * 10 + [2.0] * 10, 5)
    assert 1.9 < rising <= 2.0
    fast = ema(list(range(1, 21)), 5)
    slow = ema(list(range(1, 21)), 15)
    assert fast > slow  # faster EMA hugs an uptrend more closely


def test_rsi_neutral_when_too_short():
    assert rsi([1.0, 2.0], 14) == 50.0


def test_rsi_extremes():
    up_only = [float(i) for i in range(1, 31)]
    assert rsi(up_only, 14) == 100.0
    down_only = [float(i) for i in range(30, 0, -1)]
    assert rsi(down_only, 14) == 0.0


def test_rsi_mixed_series_in_bounds():
    closes = [
        100,
        101,
        100.5,
        102,
        101.5,
        103,
        102.5,
        104,
        103,
        105,
        104.5,
        106,
        105,
        107,
        106.5,
        108,
    ]
    value = rsi([float(c) for c in closes], 14)
    assert 50.0 < value < 100.0  # uptrend with pullbacks: bullish, not pinned
