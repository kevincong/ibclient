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
- With a ``universe`` (``universe.Membership``), ``ctx.members`` is the
  index on that day, limited to symbols with a bar that day. Members with
  no data (delisted names IB can't price) are missing, so check
  ``Result.coverage``: the share of the index the strategy could see.
"""

import itertools
import math
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

from app.core.market_calendar import NY

from .data import DataStore
from .universe import Membership

TRADING_DAYS = 252
SCHEDULES = ("daily", "weekly", "monthly")


class Context:
    """What a strategy may look at on day ``i``: history up to today."""

    def __init__(
        self,
        dates: list[date],
        prices: dict[str, list[float | None]],
        universe: Membership | None = None,
    ) -> None:
        self.dates = dates
        self._prices = prices
        self._universe = universe
        self.i = 0
        self.held: dict[str, float] = {}  # current (drifted) weights, cash excluded
        self.state: dict = {}  # free for the strategy, kept across calls

    @property
    def today(self) -> date:
        return self.dates[self.i]

    @property
    def members(self) -> list[str]:
        """Index members today that have a bar today (sorted); empty without
        a universe."""
        if self._universe is None:
            return []
        i = self.i
        return sorted(
            s
            for s in self._universe.on(self.today)
            if (series := self._prices.get(s)) is not None and series[i] is not None
        )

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
    # With a universe: (rebalance day, index members, members with a bar).
    coverage: list[tuple[date, int, int]] = field(default_factory=list)
    # Symbol -> [days held without a price that day or the day before (counted as a 0 return),
    # first such day, last such day]: a symbol whose bars start later than the run (dm_adj's IEF
    # starts 2017-08-03, the run 2006) was otherwise a flat asset, silently.
    unpriced: dict[str, list] = field(default_factory=dict)

    def unpriced_warnings(self) -> list[str]:
        """One line per symbol held on days without a price."""
        return [
            f"held {s} on {n} day(s) without a price ({first}..{last}): counted as a 0 return"
            for s, (n, first, last) in sorted(self.unpriced.items())
        ]

    def coverage_stats(self) -> dict | None:
        """Share of the index the strategy could see: min / median / last."""
        shares = sorted(priced / n for _, n, priced in self.coverage if n)
        if not shares:
            return None
        return {
            "rebalances": len(shares),
            "min": shares[0],
            "median": shares[len(shares) // 2],
            "last": self.coverage[-1][2] / self.coverage[-1][1],
        }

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


SPLIT_RATIOS = (2, 3, 4, 5, 6, 8, 10, 15, 20, 25, 30, 40, 50)


def classify_move(series: list[float | None], i: int) -> str:
    """Why bar ``i`` jumped from bar ``i - 1``: "glitch" (one bad bar: the
    next close is back near the previous one, e.g. CMCSA 2017-02-17 at half
    price in IB's TRADES and ADJUSTED_LAST alike), "split" (a step by a
    whole split ratio that stays, e.g. VFC's 4:1 in 2013 left unadjusted),
    or "move" (neither: real news, or a ticker a later company reused)."""
    a, b = series[i - 1], series[i]
    nxt = series[i + 1] if i + 1 < len(series) else None
    before = series[i - 2] if i >= 2 else None
    if (nxt and 0.85 <= nxt / a <= 1.18) or (before and 0.85 <= b / before <= 1.18):
        return "glitch"  # the bad bar itself, or the bar after it
    ratio = max(b / a, a / b)
    if any(abs(ratio / n - 1) <= 0.03 for n in SPLIT_RATIOS):
        return "split"
    return "move"


def suspect_moves(
    dates: list[date],
    prices: dict[str, list[float | None]],
    universe: Membership | None = None,
    up: float = 2.0,
    down: float = 0.4,
) -> list[tuple[str, date, float, str]]:
    """``(symbol, day, ratio, kind)`` for close-to-close moves above ``up`` x
    or below ``down`` x (on days the symbol was an index member, with a
    ``universe``); ``kind`` from ``classify_move``. Real ones exist (GME
    2021), so this only flags them; ``drop_moves`` takes them out. Blanking
    the bar is enough for all three kinds: a daily return needs both bars,
    and every signal window that spans the jump contains the blank."""
    out = []
    for symbol, series in prices.items():
        for i in range(1, len(series)):
            a, b = series[i - 1], series[i]
            if (
                a
                and b
                and not down <= b / a <= up
                and (universe is None or symbol in universe.on(dates[i]))
            ):
                out.append((symbol, dates[i], b / a, classify_move(series, i)))
    return out


def describe_moves(moves, limit: int = 12) -> str:
    """One line: counts by kind, then the first ``limit`` moves."""
    kinds = {}
    for *_, kind in moves:
        kinds[kind] = kinds.get(kind, 0) + 1
    counts = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items()))
    shown = ", ".join(f"{s} {d} x{r:.2f} {k}" for s, d, r, k in moves[:limit])
    more = f" and {len(moves) - limit} more" if len(moves) > limit else ""
    return f"{len(moves)} daily moves above x2 or below x0.4 ({counts}): {shown}{more}"


def drop_moves(prices: dict[str, list[float | None]], dates: list[date], moves) -> None:
    """Blank the bar of each ``(symbol, day, ratio, kind)`` move, so that day
    earns 0 and the symbol isn't offered as a member that day."""
    index = {d: i for i, d in enumerate(dates)}
    for symbol, day, *_ in moves:
        prices[symbol][index[day]] = None


THIN_MEMBER = 3e6  # $ a day: on sp500px the thinnest real member trades 6.6M, the wrong companies at most 2.0M


def suspect_members(
    store: DataStore,
    symbols: list[str],
    universe: Membership,
    start: date | None = None,
    end: date | None = None,
) -> list[tuple[str, int, float]]:
    """``(symbol, member days, median $ volume)`` of the members that traded too little to be one, over
    the days they were in the index. IB gives a ticker's bars to whoever holds it now, so a reused
    ticker prices another company for the old one's years (PARA: Parabolic Technologies over
    Paramount's 2022-25), and ``suspect_moves`` sees that only if a single day moves x2. A wrong
    company that trades more than ``THIN_MEMBER`` isn't caught; bars without volumes aren't judged."""
    out = []
    for symbol in symbols:
        traded = []
        for bar in store.bars(symbol, "1day"):
            day = datetime.fromtimestamp(bar.ts, NY).date()
            if (start and day < start) or (end and day > end) or symbol not in universe.on(day):
                continue
            traded.append(bar.close * bar.volume)
        if any(traded) and (median := statistics.median(traded)) < THIN_MEMBER:
            out.append((symbol, len(traded), median))
    return out


def describe_members(found: list[tuple[str, int, float]], store: DataStore) -> str:
    """One line: each member of ``suspect_members`` with the company IB has under the ticker, if saved."""
    shown = []
    for symbol, days, median in found:
        name = store.contract(symbol).get("longName")
        shown.append(
            f"{symbol} ${median / 1e6:.1f}M over {days} days" + (f" ({name})" if name else "")
        )
    return (
        f"{len(found)} index member(s) trade under ${THIN_MEMBER / 1e6:.0f}M a day, probably another "
        f"company that has the ticker now: {', '.join(shown)}"
    )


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
    universe: Membership | None = None,
) -> Result:
    """Run ``strategy`` from the first date >= ``start`` through ``end``.

    The strategy is called on that first day and then on every rebalance
    day; history before ``start`` is visible to it as warm-up. Weights are
    fractions of equity (negative = short); whatever they leave over earns
    the ``cash`` symbol's return (0 if it has none that day). ``cost_bps``
    is charged on the traded weight, cash moves excluded. ``universe``:
    point-in-time index membership, seen as ``ctx.members``.
    """
    if schedule not in SCHEDULES:
        raise ValueError(f"schedule must be one of {SCHEDULES}, got {schedule!r}")
    ctx = Context(dates, prices, universe)
    result = Result()
    first = next((i for i, d in enumerate(dates) if start is None or d >= start), None)
    if first is None:
        return result

    def day_return(symbol: str, i: int) -> float | None:
        series = prices.get(symbol)
        if not series or series[i] is None or series[i - 1] is None:
            return None
        return series[i] / series[i - 1] - 1.0  # type: ignore[operator]

    def held_return(symbol: str, i: int) -> float:
        r = day_return(symbol, i)
        if r is not None:
            return r
        seen = result.unpriced.setdefault(symbol, [0, dates[i], dates[i]])
        seen[0] += 1
        seen[2] = dates[i]
        return 0.0

    weights: dict[str, float] = {}
    pending = 0.0  # traded weight on the first day, charged on the first return
    for i in range(first, len(dates)):
        if end is not None and dates[i] > end:
            break
        if i > first:
            cash_r = (day_return(cash, i) or 0.0) if cash else 0.0
            asset_r = {s: held_return(s, i) for s in weights}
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
            if universe is not None:
                result.coverage.append((dates[i], len(universe.on(dates[i])), len(ctx.members)))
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
