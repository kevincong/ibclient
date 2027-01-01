"""The simulated market: per-second quotes and a Level 2 book inside real bars.

What is real and what is modelled:

* **Real**: every 1-minute bar's open / high / low / close / volume.
* **Modelled L1**: a per-second last-price path through each bar that starts
  at its open, touches its high and low and ends at its close; a bid/ask
  around it whose width grows with the bar's range.
* **Modelled L2**: price levels a tick apart behind the touch, sized off the
  day's volume. Bid and ask sizes are skewed by an *imbalance* process: slow
  noise plus ``edge`` x the (normalized) price move over the next
  ``edge_horizon`` seconds. ``edge`` is therefore the assumed correlation
  between book imbalance and the coming move — the one thing bars cannot tell
  us. 0 means the book carries no information; results for book-driven
  entries are only as good as this assumption, so sweep it.

Everything is deterministic for a given ``seed``.
"""

import math
import random
import zlib
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta
from itertools import pairwise

from app.core.market_calendar import NY, RTH_OPEN, is_trading_day, rth_close
from backtest.bars import Bar, DataStore, bar_row, ny_date
from backtest.book import RecordedBooks

LEVEL_SHAPE = (1.0, 1.4, 1.7, 1.9, 2.0)  # depth grows away from the touch
DURATION_DAYS = {"D": 1, "W": 5, "M": 21, "Y": 252}  # trading days per IB duration unit


@dataclass
class SimParams:
    seed: int = 1
    # Book imbalance model (see the module docstring).
    edge: float = 0.1  # correlation of imbalance with the next edge_horizon seconds' move
    edge_horizon: int = 60
    # spread of the imbalance around 0; 0.25 fits 3 recorded days (calibrate:
    # sd 0.21 sim vs 0.21 real, |imb| >= 0.5 in 5% vs 4% of reads); 0.35 had
    # the book leaning hard ~3x as often as the real one
    imb_sigma: float = 0.25
    imb_rho: float = 0.85  # per-second persistence of its fast noise
    # Tick-constrained stocks (a tick worth imb_tick_bps of the price or
    # more: thick queues a cent apart) have a different book in the
    # recordings: it leans one way for most of a session and changes
    # smoothly. The *_tick values apply to them in full, and in proportion
    # to tick / imb_tick_bps below that.
    imb_tick_bps: float = 6.0
    imb_rho_tick: float = 0.93
    # Part of the noise is a slow lean that stands for minutes (one side of
    # the book simply being heavier): imb_slow of the noise variance, plus up
    # to imb_slow_tick more for tick-constrained stocks.
    imb_slow: float = 0.15
    imb_slow_tick: float = 0.6
    imb_slow_rho: float = 0.9999  # per-second persistence of the slow lean
    # How far the last price may wander from the middle of the standing quote
    # before the quote re-centres, as a multiple of max(half a tick, a quarter
    # of the spread). 1.0 fits penny-wide (tick-constrained) names, whose real
    # quote sits still while trades bounce inside it; on multi-tick names it
    # froze the quote (calibrate 11-23..25: mid moves in 24% of seconds vs 47%
    # real). Applies in full to unconstrained names, not at all to constrained.
    quote_hold: float = 1.0
    # Amplitude of the smooth wiggle the per-second path adds between a bar's
    # open, high, low and close, as a fraction of the bar's range (the path is
    # clipped to the range, so the bar itself never changes), for names that
    # aren't tick-constrained (constrained ones keep 0.1: their simulated mid is
    # already livelier than recorded). 0.1 = the original.
    path_wiggle: float = 0.1
    level_noise: float = 0.25  # log-normal noise on each level's size
    level_noise_tick: float = 0.15
    depth_scale: float = 1.0  # multiplies every level's size
    # Quoted spread in basis points: spread_bps + spread_vol_k x the bar's range (bps)
    # + spread_liq_k x sqrt($1M / the day's average dollar volume per minute),
    # rounded to whole ticks. Fitted to 10,578 real NBBO quotes on 296 symbols
    # (2026-11-17): median 6.6 bps vs 7.2 real (the old 1.5 + 0.05 x range,
    # without the liquidity term, gave 3.9 and half the real width on thin names).
    # Minutes with real quotes in the data folder (1min_bidask, see data.py) use their
    # average spread (+ spread_bps) instead. real_spreads=0: the model everywhere.
    real_spreads: bool = True
    spread_bps: float = 0.0
    spread_vol_k: float = 0.10
    spread_liq_k: float = 3.0
    # Broker model (broker.SimBroker).
    latency: float = 0.3  # seconds between an order request and its arrival
    passive_fill: str = "through"  # resting limits fill when the touch crosses them
    # ("touch": already when the last price reaches them — optimistic)
    # SEC Rule 201 (short-sale price test): once a stock trades 10% under the prior
    # close in the regular session, and all of the next day, a short sale can't execute
    # at or below the bid (SimBroker reprices it a tick above and it rests). Off by
    # default until the 12-03 / 12-04 judges (they run on this simulator as frozen);
    # on live paper, 22 of 46 short entries 11-24..27 were under it (results/ssr).
    ssr: bool = False
    fee_plan: str = ""  # IBKR Pro plan: "fixed" / "tiered"; "" = the account's (IB_PRICING)
    # The account /health reports: "paper_trading" (the forward tests run on paper) or
    # "live_trading". Rules for live accounts only (top trade rate's daily loss limit) follow it.
    mode: str = "paper_trading"
    fee_per_share: float = 0.005  # fixed pricing (sweepable; tiered uses app.core.orders.costs)
    fee_min: float = 1.0  # per order
    fee_max_pct: float = 0.01  # of the trade's value
    portfolio_refresh: float = 60.0  # seconds between /positions/ marketPrice updates
    news_delay: float = 60.0  # seconds after its (whole-minute) stamp a headline is served
    # Trouble, to test the algos with (tests/algo_shared/test_algo_failures.py): the share of requests that never
    # get to the backend or are answered 503, and how often the algo is stopped and started again.
    fail: float = 0.0
    restarts: int = 0

    @classmethod
    def names(cls) -> set[str]:
        return {f.name for f in fields(cls)}


LIQ_BPS_CAP = 100.0  # liquidity part of the spread, at most 1%


def tick_size(price: float) -> float:
    return 0.01 if price >= 1 else 0.0001


def rth_bounds(day: date) -> tuple[float, float] | None:
    """Epoch (open, close) of the day's regular session; None on a non-trading day."""
    if not is_trading_day(day):
        return None
    return (
        datetime.combine(day, RTH_OPEN, NY).timestamp(),
        datetime.combine(day, rth_close(day), NY).timestamp(),
    )


class DaySeries:
    """One symbol's simulated seconds for one day (index 0 = ``t0``)."""

    def __init__(
        self,
        symbol: str,
        bars: list[Bar],
        params: SimParams,
        spreads: dict[float, float] | None = None,
    ) -> None:
        """``spreads``: minute -> its real average quoted spread ($); minutes
        without one use the model."""
        day = ny_date(bars[0].ts)
        self.seed = zlib.crc32(f"{params.seed}:{symbol}:{day}".encode())
        rng = random.Random(self.seed)
        self.t0 = int(bars[0].ts)
        self.rth = rth_bounds(day) or (0.0, 0.0)
        self.px: list[float] = []
        self.bid: list[float] = []
        self.ask: list[float] = []
        self.vol: list[float] = []
        tick = tick_size(bars[0].close)
        self.tick = tick
        self._quote_bid, self._quote_ticks = 0.0, 0  # the standing quote (see _extend)
        unconstrained = 1.0 - tick_constrained(tick, bars[0].close, params)
        self._hold = 1.0 - (1.0 - params.quote_hold) * unconstrained
        dollars_per_min = sum(b.volume * b.close for b in bars) / len(bars)
        self._liq_bps = min(
            LIQ_BPS_CAP, params.spread_liq_k * math.sqrt(1e6 / max(dollars_per_min, 1.0))
        )
        for bar in bars:
            gap = int(bar.ts) - (self.t0 + len(self.px))
            if gap > 0:  # minutes without a trade: the quote just sits there
                self._extend([self.px[-1]] * gap, [0.0] * gap, 0.0, params, rng, None)
            path = _bar_path(rng, bar, tick, 0.1 + (params.path_wiggle - 0.1) * unconstrained)
            weights = [rng.expovariate(1.0) for _ in path]
            total = sum(weights)
            volume = [bar.volume * w / total for w in weights]
            spread = (spreads or {}).get(bar.ts)
            self._extend(path, volume, (bar.high - bar.low) / bar.close, params, rng, spread)
        self.n = len(self.px)
        self.cum = [0.0] * (self.n + 1)  # cum[i] = volume before second i
        for i, v in enumerate(self.vol):
            self.cum[i + 1] = self.cum[i] + v
        minutes = max(1, len(bars))
        self.depth = params.depth_scale * min(20000.0, max(100.0, 0.03 * self.cum[-1] / minutes))
        self.imb = _imbalance(rng, self.px, tick, params)
        constrained = tick_constrained(tick, self.px[0], params)
        self.level_noise = (
            params.level_noise + (params.level_noise_tick - params.level_noise) * constrained
        )

    def _extend(
        self,
        path: list[float],
        volume: list[float],
        range_pct: float,
        params: SimParams,
        rng: random.Random,
        spread: float | None,
    ) -> None:
        tick = self.tick
        for price in path:
            if spread is None:
                bps = params.spread_bps + params.spread_vol_k * range_pct * 1e4 + self._liq_bps
                ticks = max(1, round(price * bps / 1e4 / tick))
                wider = 0.2 if ticks > 1 else 0.0  # flickers a tick wider
            else:  # whole ticks that average the real spread
                real = (spread + price * params.spread_bps / 1e4) / tick
                ticks = max(1, math.floor(real + 1e-9))
                wider = max(0.0, real - ticks)
            # The quote stays put while trades print inside it and is only
            # re-centred when the last price leaves the middle of it (by more
            # than half a tick and a quarter of the spread): a penny-wide
            # stock's last bounces between a bid and an ask that don't move.
            mid = self._quote_bid + self._quote_ticks * tick / 2
            if (
                self._quote_ticks != ticks
                or abs(price - mid) > self._hold * max(tick / 2, ticks * tick / 4) + 1e-9
            ):
                self._quote_bid = round(
                    math.floor((price - ticks * tick / 2) / tick + 0.5) * tick, 4
                )
                self._quote_ticks = ticks
            bid = self._quote_bid
            width = ticks + (1 if rng.random() < wider else 0)
            self.bid.append(bid)
            self.ask.append(round(bid + width * tick, 4))
        self.px.extend(path)
        self.vol.extend(volume)

    def index(self, t: float) -> int | None:
        i = int(t) - self.t0
        return i if 0 <= i < self.n else None

    def is_rth(self, t: float) -> bool:
        return self.rth[0] <= t < self.rth[1]


def _bar_path(rng: random.Random, bar: Bar, tick: float, wiggle: float = 0.1) -> list[float]:
    """60 last prices: open first, close last, high and low each touched."""
    o, h, low, c = bar.open, bar.high, bar.low, bar.close
    h, low = max(h, o, c), min(low, o, c)
    if h - low < tick / 2:
        return [o] * 59 + [c]
    # An up bar more often dips first, then rallies; a down bar the reverse.
    low_first = rng.random() < (0.65 if c >= o else 0.35)
    first, second = (low, h) if low_first else (h, low)
    points = [(0, o), (rng.randint(4, 26), first), (rng.randint(32, 55), second), (59, c)]
    out = [o] * 60
    amp, noise = wiggle * (h - low), 0.0
    for (t1, p1), (t2, p2) in pairwise(points):
        for k in range(t2 - t1):
            u = k / (t2 - t1)
            noise = 0.8 * noise + 0.6 * rng.gauss(0.0, amp)  # smooth wiggle, pinned at the ends
            value = p1 + (p2 - p1) * u + noise * 2 * math.sqrt(u * (1 - u))
            out[t1 + k] = min(h, max(low, value))
    out[59] = c
    return [round(round(p / tick) * tick, 4) for p in out]


def tick_constrained(tick: float, price: float, params: SimParams) -> float:
    """0..1: how large the tick is against the price (1 at imb_tick_bps or more)."""
    if price <= 0 or params.imb_tick_bps <= 0:
        return 0.0
    return min(1.0, tick / price * 1e4 / params.imb_tick_bps)


def _imbalance(rng: random.Random, px: list[float], tick: float, params: SimParams) -> list[float]:
    """Target book imbalance per second, in (-1, 1)."""
    n = len(px)
    diffs = [b - a for a, b in pairwise(px)]
    sigma = math.sqrt(sum(d * d for d in diffs) / len(diffs)) if diffs else 0.0
    sigma = max(sigma, tick / 4)
    edge = min(1.0, max(-1.0, params.edge))
    noise_w = math.sqrt(1 - edge * edge)
    constrained = tick_constrained(tick, px[0] if px else 0.0, params)
    rho = params.imb_rho + (params.imb_rho_tick - params.imb_rho) * constrained
    step = math.sqrt(1 - rho**2)
    slow_share = min(0.95, max(0.0, params.imb_slow + params.imb_slow_tick * constrained))
    slow_w, fast_w = math.sqrt(slow_share), math.sqrt(1 - slow_share)
    slow_step = math.sqrt(1 - params.imb_slow_rho**2)
    z = rng.gauss(0.0, 1.0)
    slow = rng.gauss(0.0, 1.0)
    out = []
    for i in range(n):
        z = rho * z + step * rng.gauss(0.0, 1.0)
        slow = params.imb_slow_rho * slow + slow_step * rng.gauss(0.0, 1.0)
        noise = fast_w * z + slow_w * slow
        ahead = min(n - 1, i + params.edge_horizon) - i
        future = (px[i + ahead] - px[i]) / (sigma * math.sqrt(ahead)) if ahead else 0.0
        value = params.imb_sigma * (noise_w * noise + edge * min(3.0, max(-3.0, future)))
        out.append(min(0.95, max(-0.95, value)))
    return out


def parse_bar_size(text: str) -> int | None:
    """IB bar size -> seconds ("1 min", "5 mins", "1 hour", "1 day"); None if unsupported."""
    try:
        count, unit = text.split()
        seconds = {"min": 60, "mins": 60, "hour": 3600, "hours": 3600, "day": 86400}[unit]
        return int(count) * seconds
    except KeyError, ValueError:
        return None


class MarketSim:
    def __init__(
        self, store: DataStore, params: SimParams, books: RecordedBooks | None = None
    ) -> None:
        self.store, self.params = store, params
        self.books = books  # recorded books served instead of the synthetic ones, where fresh
        self._series: dict[tuple[str, date], DaySeries | None] = {}
        self._current: dict[str, DaySeries] = {}  # the series last used per symbol
        self._rth: dict[date, tuple[float, float] | None] = {}
        self._ssr: dict[tuple[str, date], float | None] = {}

    # --- per-second data ---

    def series(self, symbol: str, t: float) -> DaySeries | None:
        """The symbol's simulated day covering ``t``, or None (no bars then)."""
        current = self._current.get(symbol)
        if current is not None and current.index(t) is not None:
            return current
        day = ny_date(t)
        key = (symbol, day)
        if key not in self._series:
            start = datetime.combine(day, datetime.min.time(), NY)
            bars = self.store.between(
                symbol, start.timestamp(), (start + timedelta(days=1)).timestamp()
            )
            spreads = None
            if bars and self.params.real_spreads:
                quotes = self.store.between(symbol, bars[0].ts, bars[-1].ts + 60, "1min_bidask")
                spreads = {q.ts: q.close - q.open for q in quotes if q.close > q.open}
            self._series[key] = DaySeries(symbol, bars, self.params, spreads) if bars else None
        found = self._series[key]
        if found is None or found.index(t) is None:
            return None
        self._current[symbol] = found
        return found

    def quote(self, symbol: str, t: float) -> tuple[float, float, float] | None:
        """(bid, ask, last) at ``t``; None outside the symbol's bars."""
        s = self.series(symbol, t)
        if s is None:
            return None
        i = s.index(t)
        return s.bid[i], s.ask[i], s.px[i]

    def last_price(self, symbol: str, t: float) -> float | None:
        quote = self.quote(symbol, t)
        if quote:
            return quote[2]
        bar = self.store.last_before(symbol, t)
        return bar.close if bar else None

    def book(self, symbol: str, t: float, rows: int = 5) -> tuple[list, list] | None:
        """(bids, asks) as [(price, size)], best first; None outside the bars. With
        ``books``, a recorded book at most its ``max_age`` old is served as recorded (its own
        touch, which may differ from the simulated quote that prices the fills)."""
        s = self.series(symbol, t)
        if s is None:
            return None
        if self.books is not None:
            row = self.books.at(symbol, t)
            if row is not None:
                return row.bids[:rows], row.asks[:rows]
        i = s.index(t)
        rng = random.Random(s.seed + i)
        lean, noise, tick = s.imb[i], s.level_noise, s.tick
        bids, asks = [], []
        for k in range(rows):
            base = s.depth * LEVEL_SHAPE[min(k, len(LEVEL_SHAPE) - 1)]
            bid_size = base * (1 + lean) * math.exp(rng.gauss(0.0, noise))
            ask_size = base * (1 - lean) * math.exp(rng.gauss(0.0, noise))
            bids.append((round(s.bid[i] - k * tick, 4), max(1, round(bid_size))))
            asks.append((round(s.ask[i] + k * tick, 4), max(1, round(ask_size))))
        return bids, asks

    # --- bars ---

    def _forming_bar(self, symbol: str, t: float) -> Bar | None:
        """The 1-minute bar in progress at ``t``, from the simulated seconds."""
        s = self.series(symbol, t)
        if s is None:
            return None
        i = s.index(t)
        start = i - (int(t) % 60)
        if start < 0:
            return None
        prices = s.px[start : i + 1]
        return Bar(
            float(s.t0 + start),
            prices[0],
            max(prices),
            min(prices),
            prices[-1],
            s.cum[i + 1] - s.cum[start],
        )

    def minute_bars(self, symbol: str, t: float, use_rth: bool, since: float = 0.0) -> list[Bar]:
        """1-minute bars from ``since`` up to ``t``: finished ones are real,
        the last is forming."""
        minute = int(t) - int(t) % 60
        bars = self.store.between(symbol, since, minute)
        forming = self._forming_bar(symbol, t)
        if forming:
            bars = [*bars, forming]
        if use_rth:
            kept = []
            for bar in bars:
                day = ny_date(bar.ts)
                if day not in self._rth:
                    self._rth[day] = rth_bounds(day)
                b = self._rth[day]
                if b and b[0] <= bar.ts < b[1]:
                    kept.append(bar)
            bars = kept
        return bars

    def ssr_from(self, symbol: str, t: float) -> float | None:
        """The second from which SEC Rule 201 restricts short sales of ``symbol`` on
        the day of ``t``: the day's start when yesterday triggered it (yesterday's low
        <= 0.9 x the close before), else the first regular-session second whose price
        is <= 0.9 x yesterday's close; None when it doesn't apply that day (or the
        daily bars to tell are missing). Cached per symbol-day."""
        day = ny_date(t)
        key = (symbol, day)
        if key in self._ssr:
            return self._ssr[key]
        past = [b for b in self.daily_bars(symbol, t) if ny_date(b.ts) < day]
        start = None
        s = self.series(symbol, t)
        if len(past) >= 2 and s is not None:
            prev, before = past[-1], past[-2]
            if prev.low <= 0.9 * before.close:
                start = float(s.t0)
            else:
                level = 0.9 * prev.close
                for i, px in enumerate(s.px):
                    sec = s.t0 + i
                    if s.is_rth(sec) and px <= level:
                        start = float(sec)
                        break
        self._ssr[key] = start
        return start

    def ssr(self, symbol: str, t: float) -> bool:
        """Whether Rule 201 restricts short sales of ``symbol`` at ``t``."""
        start = self.ssr_from(symbol, t)
        return start is not None and t >= start

    def auction_price(self, symbol: str, t: float) -> float | None:
        """The official close of the day of ``t`` (IB's daily bar: the closing auction's price),
        None without a daily bar for that day. The last regular-session minute's close missed it
        by a median 3.2 bp, mean 13 bp, p90 29 bp (3206 symbol-days, 12-01..12-07)."""
        today = ny_date(t)
        midnight = datetime.combine(today, datetime.min.time(), NY).timestamp()
        bars = self.store.between(symbol, midnight, midnight + 86400, "1day")
        return bars[0].close if bars and bars[0].close > 0 else None

    def daily_bars(self, symbol: str, t: float) -> list[Bar]:
        """Daily bars up to and including the day of ``t`` (today's so far)."""
        today = ny_date(t)
        midnight = datetime.combine(today, datetime.min.time(), NY).timestamp()
        daily = self.store.before(symbol, midnight, "1day")
        if not daily:  # no daily file: build the days from the minute bars
            return _aggregate(self.minute_bars(symbol, t, use_rth=True), 86400)
        return daily + _aggregate(self.minute_bars(symbol, t, True, since=midnight), 86400)

    def history(
        self, symbol: str, bar_size: str, duration: str, use_rth: bool, t: float
    ) -> list[dict]:
        """What GET /market/history would have returned at ``t``."""
        size = parse_bar_size(bar_size)
        try:
            count, unit = duration.split()
            count = int(count)
        except ValueError:
            return []
        if size is None or unit not in ("S", *DURATION_DAYS):
            return []
        if size >= 86400:
            bars = self.daily_bars(symbol, t)
            days = max(1, count // 86400) if unit == "S" else count * DURATION_DAYS[unit]
            return [bar_row(b, daily=True) for b in bars[-days:]]
        if unit == "S":
            # IB counts a duration in trading time: "3600 S" just after the
            # open reaches back into the previous session's last bars.
            bars = self.minute_bars(symbol, t, use_rth, since=t - count - 5 * 86400)
            bars = bars[-max(1, count // 60) :]
        else:
            # The last N trading days with bars: look back far enough to
            # cover weekends and holidays, then keep the latest N dates.
            days = count * DURATION_DAYS[unit]
            bars = self.minute_bars(symbol, t, use_rth, since=t - (days * 1.5 + 5) * 86400)
            keep = set(sorted({ny_date(b.ts) for b in bars})[-days:])
            bars = [b for b in bars if ny_date(b.ts) in keep]
        return [bar_row(b) for b in _aggregate(bars, size)]

    # --- scanner ---

    def scanner(self, t: float, limit: int) -> list[str]:
        """Stand-in for IB's TOP_TRADE_RATE scan: the day's symbols ranked by
        dollar volume over the last 5 minutes. The universe is the scanner
        list saved that day by ``fetch --scanner`` when there is one, else
        every symbol with bars."""
        universe = self.store.scanner(ny_date(t)) or self.store.symbols()
        ranked = []
        for symbol in universe:
            s = self.series(symbol, t)
            if s is None:
                continue
            i = s.index(t)
            traded = (s.cum[i + 1] - s.cum[max(0, i - 300)]) * s.px[i]
            if traded > 0:
                ranked.append((traded, symbol))
        return [symbol for _, symbol in sorted(ranked, reverse=True)[:limit]]


def _aggregate(bars: list[Bar], size: int) -> list[Bar]:
    """1-minute bars -> ``size``-second bars, bucketed on the New York clock."""
    if size <= 60:
        return list(bars)
    out: list[Bar] = []
    key = None
    for bar in bars:
        when = datetime.fromtimestamp(bar.ts, NY)
        if size >= 86400:
            bucket = when.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            minutes = (when.hour * 60 + when.minute) // (size // 60) * (size // 60)
            bucket = when.replace(hour=minutes // 60, minute=minutes % 60, second=0)
        if bucket != key:
            key = bucket
            out.append(Bar(bucket.timestamp(), bar.open, bar.high, bar.low, bar.close, bar.volume))
        else:
            last = out[-1]
            out[-1] = Bar(
                last.ts,
                last.open,
                max(last.high, bar.high),
                min(last.low, bar.low),
                bar.close,
                last.volume + bar.volume,
            )
    return out
