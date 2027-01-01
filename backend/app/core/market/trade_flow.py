"""Pure order-flow and relative-volume math (no IB calls), shared by the
``/market/flow`` and ``/market/rvol`` endpoints.

Trade classification follows Lee & Ready (1991): a trade at or above the
prevailing ask is buyer-initiated, at or below the bid seller-initiated,
otherwise by which side of the midpoint it printed on; trades at the
midpoint, or with no prevailing quote, fall back to the tick test (uptick =
buy, downtick = sell, zero tick = same as the previous trade).
"""

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.core.ib.ib_numbers import bar_time, num

# A quote older than this doesn't describe the market a trade hit.
MAX_QUOTE_AGE = timedelta(seconds=2)


@dataclass(frozen=True)
class Trade:
    time: datetime
    price: float
    size: float


@dataclass(frozen=True)
class Quote:
    time: datetime
    bid: float
    ask: float


def classify_trades(
    trades: Sequence[Trade], quotes: Sequence[Quote]
) -> list[tuple[Trade, int, bool]]:
    """(trade, side, by_quote) per trade in time order; side is +1 buy,
    -1 sell, 0 unknown; by_quote tells whether the quote rule decided it."""
    quotes = sorted(quotes, key=lambda q: q.time)
    qtimes = [q.time for q in quotes]
    out = []
    last_price, last_side = None, 0
    for t in sorted(trades, key=lambda t: t.time):
        side, by_quote = 0, False
        i = bisect_right(qtimes, t.time) - 1
        if i >= 0:
            q = quotes[i]
            if t.time - q.time <= MAX_QUOTE_AGE and 0 < q.bid <= q.ask:
                mid = (q.bid + q.ask) / 2
                if t.price >= q.ask or (t.price > mid):
                    side, by_quote = 1, True
                elif t.price <= q.bid or (t.price < mid):
                    side, by_quote = -1, True
        if side == 0 and last_price is not None:  # tick test
            side = 1 if t.price > last_price else -1 if t.price < last_price else last_side
        out.append((t, side, by_quote))
        if t.price != last_price:
            last_price = t.price
        last_side = side or last_side
    return out


def flow_stats(
    trades: Sequence[Trade], quotes: Sequence[Quote], end: datetime, seconds: float
) -> dict:
    """Buy/sell-initiated volume over the ``seconds`` before ``end`` (only as
    far back as ``trades`` reaches — ``span_s`` says how far that was)."""
    start = end - timedelta(seconds=seconds)
    classified = [c for c in classify_trades(trades, quotes) if start <= c[0].time <= end]
    vol = {1: 0.0, -1: 0.0, 0: 0.0}
    notional = 0.0
    for t, side, _ in classified:
        vol[side] += t.size
        notional += t.price * t.size
    total = sum(vol.values())
    directional = vol[1] + vol[-1]
    times = [c[0].time for c in classified]
    return {
        "trades": len(classified),
        "volume": total,
        "buy_volume": vol[1],
        "sell_volume": vol[-1],
        "neutral_volume": vol[0],
        "buy_ratio": round(vol[1] / directional, 4) if directional else None,
        "quote_rule_share": (
            round(sum(1 for c in classified if c[2]) / len(classified), 4) if classified else None
        ),
        "vwap": round(notional / total, 4) if total else None,
        "last_price": classified[-1][0].price if classified else None,
        "span_s": round((times[-1] - times[0]).total_seconds(), 1) if times else 0.0,
        "window_end": end.isoformat(),
    }


def relative_volume(bars: Sequence) -> dict | None:
    """Time-of-day relative volume from intraday bars spanning several
    sessions (objects with ``date`` datetime and ``volume``): today's
    cumulative volume up to the latest bar's time, divided by the average
    cumulative volume up to that same time on the earlier sessions."""
    by_day: dict[date, list] = {}
    for b in bars:
        vol, when = num(b.volume), bar_time(b.date)
        if isinstance(when, datetime) and vol and vol > 0:
            by_day.setdefault(when.date(), []).append((when, vol))
    if len(by_day) < 2:
        return None
    days = sorted(by_day)
    today = days[-1]
    cutoff = max(t for t, _ in by_day[today]).timetz()
    today_vol = sum(v for _, v in by_day[today])
    prior = [sum(v for t, v in by_day[d] if t.timetz() <= cutoff) for d in days[:-1]]
    prior = [v for v in prior if v > 0]
    if not prior:
        return None
    avg = sum(prior) / len(prior)
    return {
        "rvol": round(today_vol / avg, 3),
        "today_volume": today_vol,
        "avg_volume_to_time": round(avg, 1),
        "days": len(prior),
        "as_of": datetime.combine(today, cutoff).isoformat(),
    }
