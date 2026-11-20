"""Daily portfolio backtests: target weights decided on daily closes.

For strategies that hold for days to months (trend, momentum, rotation,
calendar effects), where the minute-level simulation in ``runner.py`` is
too slow over many years and adds nothing. A strategy is a function of a
``Context`` that returns target weights; the engine holds them close to
close, lets them drift with prices, charges a cost on turnover, and parks
the rest in a cash symbol.

Rules that keep it honest:
- A strategy sees closes up to and including today only (``Context``
  refuses to look further), and its weights earn from tomorrow's return.
- Use dividend-adjusted daily bars (``fetch --daily ... --adjusted``):
  TRADES bars leave dividends out, so a T-bill ETF looks flat.
- A symbol missing a bar on a day earns 0 that day (no fill).
"""

import itertools
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

from app.core.market_calendar import NY

from .data import DataStore

TRADING_DAYS = 252
SCHEDULES = ("daily", "weekly", "monthly")


class Context:
    """What a strategy may look at on day ``i``: history up to today."""

    def __init__(self, dates: list[date], prices: dict[str, list[float | None]]) -> None:
        self.dates = dates
        self._prices = prices
        self.i = 0
        self.held: dict[str, float] = {}  # current (drifted) weights, cash excluded
        self.state: dict = {}  # free for the strategy, kept across calls

    @property
    def today(self) -> date:
        return self.dates[self.i]

    def closes(self, symbol: str, n: int) -> list[float] | None:
        """The last ``n`` closes up to today, or None if any is missing."""
        series = self._prices.get(symbol)
        if series is None or n < 1 or self.i - n + 1 < 0:
            return None
        window = series[self.i - n + 1 : self.i + 1]
        return None if any(p is None for p in window) else window  # type: ignore[return-value]

    def ret(self, symbol: str, n: int) -> float | None:
        """Return over the last ``n`` bars (close ``n`` bars ago to today)."""
        window = self.closes(symbol, n + 1)
        return None if window is None else window[-1] / window[0] - 1.0

    def vol(self, symbol: str, n: int) -> float | None:
        """Annualized volatility of the last ``n`` daily log returns."""
        window = self.closes(symbol, n + 1)
        if window is None or n < 2:
            return None
        r = [math.log(b / a) for a, b in itertools.pairwise(window)]
        mean = sum(r) / n
        return math.sqrt(sum((x - mean) ** 2 for x in r) / (n - 1) * TRADING_DAYS)


Strategy = Callable[[Context], dict[str, float]]


@dataclass
class Result:
    dates: list[date] = field(default_factory=list)
    returns: list[float] = field(default_factory=list)  # portfolio, after costs
    cash_returns: list[float] = field(default_factory=list)
    turnover: list[float] = field(default_factory=list)  # traded weight that day

    def stats(self, start: date | None = None, end: date | None = None) -> dict:
        rows = [
            (r, c, t)
            for d, r, c, t in zip(
                self.dates, self.returns, self.cash_returns, self.turnover, strict=True
            )
            if (start is None or d >= start) and (end is None or d <= end)
        ]
        n = len(rows)
        if n < 2:
            return {"days": n}
        equity, peak, max_dd = 1.0, 1.0, 0.0
        for r, _, _ in rows:
            equity *= 1 + r
            peak = max(peak, equity)
            max_dd = max(max_dd, 1 - equity / peak)
        excess = [r - c for r, c, _ in rows]
        mean = sum(excess) / n
        sd = math.sqrt(sum((x - mean) ** 2 for x in excess) / (n - 1))
        all_r = [r for r, _, _ in rows]
        mean_r = sum(all_r) / n
        sd_r = math.sqrt(sum((x - mean_r) ** 2 for x in all_r) / (n - 1))
        years = n / TRADING_DAYS
        return {
            "days": n,
            "total": equity - 1,
            "cagr": equity ** (1 / years) - 1,
            "vol": sd_r * math.sqrt(TRADING_DAYS),
            "sharpe": mean / sd * math.sqrt(TRADING_DAYS) if sd > 0 else 0.0,
            "max_dd": max_dd,
            "turnover_per_year": sum(t for _, _, t in rows) / years,
        }


def load_prices(
    store: DataStore, symbols: list[str]
) -> tuple[list[date], dict[str, list[float | None]]]:
    """Daily closes aligned on the union of the symbols' dates."""
    by_symbol: dict[str, dict[date, float]] = {}
    for symbol in symbols:
        bars = store.bars(symbol, "1day")
        by_symbol[symbol] = {datetime.fromtimestamp(b.ts, NY).date(): b.close for b in bars}
    dates = sorted({d for closes in by_symbol.values() for d in closes})
    prices = {s: [closes.get(d) for d in dates] for s, closes in by_symbol.items()}
    return dates, prices


def is_rebalance(dates: list[date], i: int, schedule: str) -> bool:
    """Daily: every day. Weekly / monthly: the last trading day of the
    week / month (the next date in the calendar starts a new one)."""
    if schedule == "daily":
        return True
    if i + 1 >= len(dates):
        return False
    a, b = dates[i], dates[i + 1]
    if schedule == "weekly":
        return a.isocalendar()[:2] != b.isocalendar()[:2]
    if schedule == "monthly":
        return (a.year, a.month) != (b.year, b.month)
    raise ValueError(f"schedule must be one of {SCHEDULES}, got {schedule!r}")


def backtest(
    dates: list[date],
    prices: dict[str, list[float | None]],
    strategy: Strategy,
    start: date | None = None,
    end: date | None = None,
    schedule: str = "monthly",
    cost_bps: float = 5.0,
    cash: str | None = "BIL",
) -> Result:
    """Run ``strategy`` from the first date >= ``start`` through ``end``.

    The strategy is called on that first day and then on every rebalance
    day; history before ``start`` is visible to it as warm-up. Weights are
    fractions of equity (negative = short); whatever they leave over earns
    the ``cash`` symbol's return (0 if it has none that day). ``cost_bps``
    is charged on the traded weight, cash moves excluded.
    """
    if schedule not in SCHEDULES:
        raise ValueError(f"schedule must be one of {SCHEDULES}, got {schedule!r}")
    ctx = Context(dates, prices)
    result = Result()
    first = next((i for i, d in enumerate(dates) if start is None or d >= start), None)
    if first is None:
        return result

    def day_return(symbol: str, i: int) -> float:
        series = prices.get(symbol)
        if not series or series[i] is None or series[i - 1] is None:
            return 0.0
        return series[i] / series[i - 1] - 1.0  # type: ignore[operator]

    weights: dict[str, float] = {}
    pending = 0.0  # traded weight on the first day, charged on the first return
    for i in range(first, len(dates)):
        if end is not None and dates[i] > end:
            break
        if i > first:
            cash_r = day_return(cash, i) if cash else 0.0
            asset_r = {s: day_return(s, i) for s in weights}
            invested = sum(weights.values())
            port = sum(w * asset_r[s] for s, w in weights.items()) + (1 - invested) * cash_r
            if 1 + port > 0:  # drift the weights with prices
                weights = {s: w * (1 + asset_r[s]) / (1 + port) for s, w in weights.items()}
            result.dates.append(dates[i])
            result.returns.append(port - pending * cost_bps / 10_000)
            result.cash_returns.append(cash_r)
            result.turnover.append(pending)
            pending = 0.0
        if i == first or is_rebalance(dates, i, schedule):
            ctx.i, ctx.held = i, dict(weights)
            target = {s: w for s, w in strategy(ctx).items() if s != cash and abs(w) > 1e-12}
            traded = sum(abs(target.get(s, 0.0) - weights.get(s, 0.0)) for s in {*target, *weights})
            weights = target
            if result.returns:  # trade at today's close: the cost lands on today
                result.returns[-1] -= traded * cost_bps / 10_000
                result.turnover[-1] += traded
            else:
                pending += traded
    return result


def parse_date(text: str | None) -> date | None:
    return date.fromisoformat(text) if text else None
