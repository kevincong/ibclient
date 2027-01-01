"""SEC Rule 201, the short sale restriction (SSR): the pure rule behind ``GET /market/ssr/{symbol}``.

The backtester's ``backtest.performance.execq.SsrBook`` applies the same rule to saved bars (a test pins that they
agree; it keeps its own copy until the judges reading it have run).

A stock's short sales are restricted (they can't take the bid, so a short rests a tick above it)
for the rest of a day on which its price fell to 10% or more below the previous day's close, and for
the whole next trading day. The trigger is set in regular hours only (SEC Rule 201 FAQ 1.2).

Prices here are IB's bars (consolidated trades); the listing market's own trigger price can differ by
cents, so a low within a few cents of the trigger price can be read either way.
"""

from datetime import date, timedelta

from app.core.market_calendar import is_trading_day

SSR_DROP = 0.9  # a price at or below 90% of the previous close triggers the restriction


def previous_trading_day(d: date) -> date:
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def next_trading_day(d: date) -> date:
    """``d`` itself when it is a trading day, else the next one."""
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def trigger_price(prev_close: float) -> float:
    return SSR_DROP * prev_close


def triggered(low: float, prev_close: float) -> bool:
    """Whether a day whose regular-session low so far is ``low`` has triggered the restriction."""
    return low <= trigger_price(prev_close)


def restricted(
    prev_low: float | None,
    day_before_close: float | None,
    prev_close: float | None,
    today_low: float | None,
) -> bool | None:
    """Whether short sales are restricted on a day.

    ``prev_low`` / ``prev_close``: the previous trading day's regular-session low and close;
    ``day_before_close``: the close of the trading day before that; ``today_low``: the day's
    regular-session low so far, None before any regular-session trade (no trigger yet).
    None (unknown) when the previous two days aren't known.
    """
    if prev_low is None or day_before_close is None or prev_close is None:
        return None
    if triggered(prev_low, day_before_close):
        return True  # triggered yesterday: restricted the whole of today
    return today_low is not None and triggered(today_low, prev_close)
