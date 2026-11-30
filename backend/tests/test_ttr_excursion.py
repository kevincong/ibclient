"""ttr journal MFE / MAE: each minute's print range clipped to its quote envelope."""

import asyncio
from datetime import datetime, timedelta

from app.core.market_calendar import NY

ENTRY = datetime(2026, 11, 30, 10, 0, 30, tzinfo=NY)


def _bar(minute, low, high):
    start = ENTRY.replace(second=0) + timedelta(minutes=minute)
    return {"date": start.isoformat(), "open": low, "high": high, "low": low, "close": high}


def _refine(monkeypatch, trades, quote_bars, side=1):
    import top_trade_rate_algo as tt

    algo = tt.TopTradeRateAlgo()
    asked = []

    async def history(symbol, bar_size, duration, use_rth, adjusted=False, quotes=False):
        asked.append(quotes)
        return quote_bars if quotes else trades

    monkeypatch.setattr(algo.backend, "history", history)
    pos = tt.ActivePosition("ABC", 100, 50.0, ENTRY, side=side)
    pos.exit_at = ENTRY + timedelta(minutes=5)
    asyncio.run(algo._refine_excursion(pos, 50.1))
    return pos, asked


def test_a_print_beyond_every_quote_is_clipped_to_the_envelope(monkeypatch):
    trades = [_bar(1, 49.9, 50.2), _bar(2, 49.95, 57.0), _bar(3, 43.0, 50.1)]  # two bad prints
    quotes = [_bar(1, 49.89, 50.21), _bar(2, 49.94, 50.31), _bar(3, 49.8, 50.12)]
    pos, asked = _refine(monkeypatch, trades, quotes)
    assert sorted(asked) == [False, True]
    assert pos.high_price == 50.31 and pos.low_price == 49.8
    assert pos.best_price == 50.31 and pos.worst_price == 49.8


def test_a_minute_without_a_quote_bar_keeps_its_print_range(monkeypatch):
    trades = [_bar(1, 49.9, 50.2), _bar(2, 49.95, 50.4)]
    pos, _ = _refine(monkeypatch, trades, [_bar(1, 49.89, 50.21)])
    assert pos.high_price == 50.4 and pos.low_price == 49.9


def test_bars_overlapping_entry_or_exit_still_skipped_and_shorts_mirror(monkeypatch):
    trades = [_bar(0, 40.0, 60.0), _bar(2, 49.5, 50.05), _bar(5, 40.0, 60.0)]
    quotes = [_bar(2, 49.6, 50.0)]
    pos, _ = _refine(monkeypatch, trades, quotes, side=-1)
    assert (pos.high_price, pos.low_price) == (50.1, 49.6)  # exit price 50.1 is the high
    assert pos.best_price == 49.6 and pos.worst_price == 50.1


def test_a_close_noticed_after_a_restart_without_fills_reads_no_bars(monkeypatch):
    """Its exit time is when the restart noticed it (11-24: days after the real exit), so
    bars would measure moves after the trade; it keeps the excursion tracked while managed."""
    import top_trade_rate_algo as tt

    # conftest sends the journal to a temp folder, never backend/algo/logs
    algo = tt.TopTradeRateAlgo()
    calls = []

    async def history(*a, **kw):
        calls.append(kw)
        return [_bar(1, 1.0, 999.0)]

    monkeypatch.setattr(algo.backend, "history", history)
    pos = tt.ActivePosition("ABC", 100, 50.0, ENTRY, high_price=50.2, low_price=49.9)
    pos.exit_at = ENTRY + timedelta(days=7)
    asyncio.run(algo._journal(pos, "closed_while_stopped", 50.1, -5.0, None))
    assert calls == [] and (pos.high_price, pos.low_price) == (50.2, 49.9)
    asyncio.run(algo._journal(pos, "stop", 50.1, -5.0, 1.0))  # a seen exit still refines
    assert len(calls) == 2
