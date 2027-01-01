"""Execution quality: each order's fills against the quote it was sent into.

``python -m backtest execq [DAY ...]`` reads saved days of executions
(``backtest/data/executions/DAY.json``, stock only) and, for every order whose fills
carry an arrival quote (``arrivalBid`` / ``arrivalAsk``, the bid / ask streaming when
the backend sent it: ``app/core/orders/arrivals.py``), measures its cost against the arrival
mid:

- ``cost_bp`` = signed distance of the order's average fill price from the arrival
  mid, in basis points of the mid: positive = paid (bought above / sold below the mid),
  negative = earned;
- ``cost_hs`` = the same in half-spreads of the arrival quote: 1 = filled at the far
  touch (a plain marketable order), 0 = at the mid, below 0 = inside or better (a
  passive fill), above 1 = beyond the far touch (the book moved, or a sweep);
- ``cost_usd`` = shares x the signed distance, the dollars it cost vs the mid.

Reported for the day(s): how many orders carry an arrival (coverage; an order without
one wasn't preceded by a streaming quote, or was a stop / bracket child), then the
medians and the dollar total by owner (``orderRef``), liquidity (``add`` / ``remove`` /
``routed`` / ``mixed`` from IB's ``lastLiquidity``), session (at the first fill) and arrival
source (``quote``: the NBBO line; ``depth``: the top of an open Level 2 book, which covers only
some venues and can be wider; rows saved before the source existed read as ``quote``), and,
for short sales, whether SEC Rule 201 (the short sale restriction, SSR) was in force; and
coverage by owner and leg (``open`` / ``close``), so a leg that is never measured shows: an
order is a close when IB booked realized P&L on one of its fills (``realizedPNL``: 0 or null
on an opening fill, a number on a closing one; account-level, so a sell that reduces another
owner's long counts as a close). On 11-30..12-03 gap continuation's 15:55 closes were 1 of
17 measured: nothing streamed their quote when they were sent.
Arrivals older than ``STALE_S`` seconds are counted, not measured: the line may have
moved since.

Stop fills: an order whose fills carry ``stopOrderType`` / ``stopPrice`` (``app/core/orders/stop_fills.py``:
the stop level TWS last reported before the fill, a trail's ratcheted ``trailStopPrice``) is
measured against that level: ``stop_bp`` = side x (fill - stop) / stop in bp, positive = filled
past the stop (paid), and ``stop_usd`` = shares x that distance; grouped by owner and by stop
type, since a trail's (TRAIL / TRAIL LIMIT / FIX PEGGED) reported level can lag its last ratchet,
which reads as a fill better than the stop. Beside it, the fill vs the mid of the quote already
streaming when the stop filled (``stopBid`` / ``stopAsk``), in half-spreads, when that quote is
fresh (``STALE_S``) and its mid within ``STOP_QUOTE_OFF`` of the fill: a line that had stopped
updating can carry a young age and a price 1% away (ttr 12-09, MSTR 70.36 vs a 69.27 fill), so
those are counted, not measured. The fills in ``excluded.json`` (e2e tests, fee probes) are reported on
their own.

Short sales and SSR: a sell is a short sale when the account's position in the symbol
before it, summed over every saved day's fills up to it, is zero or short (IB nets an
account's shares by symbol; a position older than the saved fills is unknown to it, so a
long held from before them reads as a short sale). Under Rule 201 a short sale can't take
the bid, so it rests a tick above it and fills passively or late: the report shows the short
sales' cost with and without the restriction. Restricted (``ssr`` True) when, from saved
bars (``BARS_DIRS``: daily bars, or the regular-session minutes, for the days before; the
day's regular-session minutes finished before the first fill):
- the previous trading day's regular-session low was <= 0.9 x the close the day before it
  (a trigger lasts the rest of its day and the whole next day), or
- a regular-session minute that day closed out at a low <= 0.9 x the previous close (the
  trigger is set in regular hours only: SEC Rule 201 FAQ 1.2).
None (unknown) when the bars to tell are missing: the previous two trading days, or that
day's minutes up to the order. Bar lows are IB's: the listing market's trigger price can
differ by cents.
"""

import os
import statistics
from datetime import date, datetime, timedelta

from app.core.market_calendar import NY, is_trading_day, session
from backtest.bars import DataStore, ny_date
from backtest.performance.fees import _klass, _session, load_day
from backtest.performance.reconcile import _when
from backtest.performance.scorecard import EXECUTIONS_DIR, load_excluded, saved_days

STALE_S = 5.0
STOP_QUOTE_OFF = 0.005  # a stop-time quote whose mid is further than this from the fill: not used
SSR_DROP = 0.9
BARS_DIRS = ("backtest/data/scans_bars", "backtest/data/ttr_dyn")


def _side(fs: list[dict]) -> int | None:
    sides = {f.get("side") for f in fs}
    if sides == {"BOT"}:
        return 1
    if sides == {"SLD"}:
        return -1
    return None


def _num(value) -> float | None:
    try:
        v = float(value)
    except TypeError, ValueError:
        return None
    return v if v == v else None


def _prev_trading_day(d: date) -> date:
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def _regular(ts: float) -> bool:
    return session(datetime.fromtimestamp(ts, NY)) == "RTH"


class SsrBook:
    """Whether Rule 201 restricted a symbol's short sales at a moment, from saved bars."""

    def __init__(self, dirs: list[str]) -> None:
        self.stores = [DataStore(d) for d in dirs if os.path.isdir(d)]

    @classmethod
    def of(cls, stores: list[DataStore]) -> SsrBook:
        """A book over stores already open (the simulator's own)."""
        book = cls([])
        book.stores = list(stores)
        return book

    def _minutes(self, symbol: str, d: date) -> list:
        start = datetime.combine(d, datetime.min.time(), NY).timestamp()
        for store in self.stores:
            bars = [b for b in store.between(symbol, start, start + 86400) if _regular(b.ts)]
            if bars:
                return bars
        return []

    def _day(self, symbol: str, d: date) -> tuple[float, float] | None:
        """(regular-session low, close) of ``d``: its daily bar, else its minutes."""
        midnight = datetime.combine(d, datetime.min.time(), NY).timestamp()
        for store in self.stores:
            daily = store.between(symbol, midnight, midnight + 1, "1day")
            if daily:
                return daily[0].low, daily[0].close
        bars = self._minutes(symbol, d)
        return (min(b.low for b in bars), bars[-1].close) if bars else None

    def restricted(self, symbol: str, t: float) -> bool | None:
        d = ny_date(t)
        prev = _prev_trading_day(d)
        y, before = self._day(symbol, prev), self._day(symbol, _prev_trading_day(prev))
        if y is None or before is None:
            return None
        if y[0] <= SSR_DROP * before[1]:
            return True  # triggered yesterday: restricted all day
        if not _regular(t) and datetime.fromtimestamp(t, NY).hour < 12:
            return False  # before the open: no trigger yet today
        done = [b for b in self._minutes(symbol, d) if b.ts + 60 <= t]
        if not done:
            return None
        return any(b.low <= SSR_DROP * y[1] for b in done)


def _first_time(fs: list[dict]) -> float | None:
    times = [_when(f["time"]).timestamp() for f in fs if f.get("time")]
    return min(times) if times else None


def mark_short_sales(rows: list[dict], fills: list[dict], prior: list[dict]) -> None:
    """Set each row's ``short``: a sell from a flat or short account position (see the
    module notes). ``prior`` = the saved fills of the days before."""
    position: dict[str, float] = {}
    for f in prior:
        if f.get("secType", "STK") == "STK":
            sign = 1 if f.get("side") == "BOT" else -1
            position[f.get("symbol")] = position.get(f.get("symbol"), 0.0) + sign * abs(
                float(f["shares"])
            )
    ordered = sorted(rows, key=lambda r: (r["t"] is None, r["t"] or 0.0))
    for r in ordered:
        before = position.get(r["symbol"], 0.0)
        r["short"] = r["side"] == -1 and before <= 0
        if r["side"] is not None:
            position[r["symbol"]] = before + r["side"] * r["shares"]


def order_rows(fills: list[dict]) -> list[dict]:
    """One row per stock order: its fills, side, arrival quote and the cost vs its mid."""
    orders: dict = {}
    for f in fills:
        if f.get("secType", "STK") != "STK":
            continue
        orders.setdefault(f.get("permId") or f.get("orderId"), []).append(f)
    rows = []
    for key, fs in orders.items():
        sh = sum(abs(float(f["shares"])) for f in fs)
        price = sum(abs(float(f["shares"])) * float(f["price"]) for f in fs) / sh if sh else 0.0
        with_arrival = next((f for f in fs if _num(f.get("arrivalBid")) is not None), None)
        bid = _num(with_arrival.get("arrivalBid")) if with_arrival else None
        ask = _num(with_arrival.get("arrivalAsk")) if with_arrival else None
        age = _num(with_arrival.get("arrivalAgeS")) if with_arrival else None
        source = (with_arrival.get("arrivalSource") or "quote") if with_arrival else "none"
        side = _side(fs)
        row = {
            "order": key,
            "symbol": fs[0].get("symbol", "?"),
            "owner": fs[0].get("orderRef") or "manual",
            "side": side,
            "shares": sh,
            "price": price,
            "liquidity": _klass(fs),
            "session": _session(fs),
            "bid": bid,
            "ask": ask,
            "age_s": age,
            "source": source,
            "status": "measured",
            "cost_bp": None,
            "cost_hs": None,
            "cost_usd": None,
            "exec_ids": [str(f.get("execId")) for f in fs],
            "t": _first_time(fs),
            "short": False,
            "ssr": None,
            "leg": "close" if any(_num(f.get("realizedPNL")) for f in fs) else "open",
        }
        row.update(_stop_fields(fs, side, sh, price))
        if bid is None or ask is None or ask < bid or not sh or side is None:
            row["status"] = "no arrival" if bid is None else "unusable"
        elif age is not None and age > STALE_S:
            row["status"] = "stale"
        else:
            mid = (bid + ask) / 2
            dist = side * (price - mid)
            row["cost_bp"] = dist / mid * 1e4
            row["cost_hs"] = dist / ((ask - bid) / 2) if ask > bid else None
            row["cost_usd"] = dist * sh
        rows.append(row)
    return rows


def _stop_fields(fs: list[dict], side: int | None, sh: float, price: float) -> dict:
    """A stop fill's level, its slippage past it and its fill vs the quote at the stop."""
    with_stop = next((f for f in fs if f.get("stopOrderType")), None)
    out: dict = {"stop_type": None, "stop_price": None, "stop_bp": None, "stop_usd": None}
    out |= {"stop_hs": None, "stop_quote": "none"}
    if with_stop is None:
        return out
    out["stop_type"] = with_stop["stopOrderType"]
    stop = _num(with_stop.get("stopPrice"))
    out["stop_price"] = stop
    if stop is None or not stop > 0 or side is None or not sh:
        return out
    out["stop_bp"] = (
        side * (price - stop) / stop * 1e4 + 0.0
    )  # + 0.0: a sell at the stop reads 0, not -0
    out["stop_usd"] = side * (price - stop) * sh + 0.0
    bid, ask = _num(with_stop.get("stopBid")), _num(with_stop.get("stopAsk"))
    age = _num(with_stop.get("stopQuoteAgeS"))
    if bid is None or ask is None or not ask > bid:
        return out
    mid = (bid + ask) / 2
    if age is not None and age > STALE_S:
        out["stop_quote"] = "stale"
    elif abs(price - mid) > STOP_QUOTE_OFF * mid:
        out["stop_quote"] = "off"
    else:
        out["stop_quote"] = "used"
        out["stop_hs"] = side * (price - mid) / ((ask - bid) / 2)
    return out


def _stop_summary(rows: list[dict]) -> str:
    m = [r for r in rows if r["stop_bp"] is not None]
    if not m:
        return f"{len(rows)} stop orders, none with a level"
    bps = [r["stop_bp"] for r in m]
    worse, better = sum(b > 0 for b in bps), sum(b < 0 for b in bps)
    quoted = [r["stop_hs"] for r in m if r["stop_quote"] == "used"]
    off = sum(r["stop_quote"] in ("off", "stale") for r in m)
    return (
        f"{len(m)} of {len(rows)} with a level: median {statistics.median(bps):+.1f} bp, "
        f"mean {statistics.mean(bps):+.1f} bp past the stop, ${sum(r['stop_usd'] for r in m):+.2f}; "
        f"{worse} past it, {len(m) - worse - better} at it, {better} better; vs the quote at the "
        f"stop: {len(quoted)} measured, median {_fmt(_median(quoted), '+.2f')} half-spreads"
        f" ({off} quote(s) stale or off the fill)"
    )


def _stop_lines(day: list[dict]) -> list[str]:
    stops = [r for r in day if r["stop_type"]]
    if not stops:
        return []
    lines = [f"stop fills vs their stop level: {_stop_summary(stops)}"]
    for title, key in (("owner", lambda r: r["owner"]), ("type", lambda r: r["stop_type"])):
        groups: dict = {}
        for r in stops:
            groups.setdefault(key(r), []).append(r)
        lines += [f"  {title} {g}: {_stop_summary(rs)}" for g, rs in sorted(groups.items())]
    worst = sorted((r for r in stops if r["stop_usd"] is not None), key=lambda r: -r["stop_usd"])[
        :3
    ]
    if worst:
        lines.append("  costliest stop fills:")
        lines += [
            f"    {r['symbol']:<6} {r['stop_type']:<10} {r['shares']:>6g} sh @ {r['price']:.4f} "
            f"stop {r['stop_price']:.4f} {r['owner']:<24} {r['stop_bp']:+.1f} bp ${r['stop_usd']:+.2f}"
            for r in worst
        ]
    return lines


def _median(values: list) -> float | None:
    v = [x for x in values if x is not None]
    return statistics.median(v) if v else None


def _fmt(v: float | None, spec: str) -> str:
    return "n/a" if v is None else format(v, spec)


def _summary(rows: list[dict]) -> str:
    m = [r for r in rows if r["status"] == "measured"]
    if not m:
        return f"{len(rows)} orders, none measured"
    usd = sum(r["cost_usd"] for r in m)
    return (
        f"{len(m)} of {len(rows)} measured: median {_fmt(_median([r['cost_bp'] for r in m]), '+.1f')} bp, "
        f"{_fmt(_median([r['cost_hs'] for r in m]), '+.2f')} half-spreads; ${usd:+.2f} vs the mid"
    )


def _grouped(rows: list[dict], key, title: str) -> list[str]:
    groups: dict = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    return [f"  {title} {g}: {_summary(rs)}" for g, rs in sorted(groups.items())]


def report(
    fills: list[dict],
    excluded: dict[str, str] | None = None,
    prior: list[dict] | None = None,
    ssr: SsrBook | None = None,
) -> str:
    excluded = excluded or {}
    rows = order_rows(fills)
    mark_short_sales(rows, fills, prior or [])
    for r in rows:
        if r["short"] and ssr is not None and r["t"] is not None:
            r["ssr"] = ssr.restricted(r["symbol"], r["t"])
    if not rows:
        return "execution quality: no stock orders"
    test = [r for r in rows if any(e in excluded for e in r["exec_ids"])]
    day = [r for r in rows if r not in test]
    counts = {s: sum(r["status"] == s for r in day) for s in ("measured", "no arrival", "stale")}
    lines = [
        f"execution quality vs the arrival mid: {_summary(day)}",
        f"  coverage: {counts['measured']} measured, {counts['no arrival']} without an arrival "
        f"(stops, bracket children, no streaming line, another client), {counts['stale']} with "
        f"an arrival older than {STALE_S:g} s",
    ]
    lines += _grouped(day, lambda r: r["owner"], "owner")
    lines += _grouped(day, lambda r: r["liquidity"], "liquidity")
    lines += _grouped(day, lambda r: r["session"], "session")
    lines += _grouped(day, lambda r: r["source"], "arrival source")
    lines += _grouped(day, lambda r: f"{r['owner']} {r['leg']}", "owner, leg")
    shorts = [r for r in day if r["short"]]
    if shorts:
        label = {True: "restricted", False: "not restricted", None: "unknown (no bars)"}
        lines += _grouped(shorts, lambda r: label[r["ssr"]], "short sales, SSR")
    measured = [r for r in day if r["status"] == "measured"]
    if measured:
        lines.append("  costliest orders:")
        lines += [_row(r) for r in sorted(measured, key=lambda r: -r["cost_usd"])[:5]]
    lines += _stop_lines(day)
    if test:
        lines.append(f"excluded (e2e / probe) orders: {_summary(test)}")
        lines += [_row(r) for r in test if r["status"] == "measured"]
    return "\n".join(lines)


def _row(r: dict) -> str:
    side = {1: "BUY", -1: "SELL"}.get(r["side"], "?")
    return (
        f"    {r['symbol']:<6} {side:<4} {r['shares']:>6g} sh @ {r['price']:.4f} "
        f"arrival {r['bid']:.4f}/{r['ask']:.4f} {r['liquidity']:<7} {r['owner']:<24} "
        f"{r['cost_bp']:+.1f} bp {_fmt(r['cost_hs'], '+.2f')} hs ${r['cost_usd']:+.2f}"
    )


def main(days: list[str], folder: str = EXECUTIONS_DIR, bars: list[str] | None = None) -> str:
    fills: list[dict] = []
    names = []
    for d in days or [None]:
        name, rows = load_day(d, folder)
        names.append(name)
        fills += rows
    prior: list[dict] = []
    for d in saved_days(folder, min(names)):
        if d < min(names):
            prior += load_day(d, folder)[1]
    book = SsrBook(list(bars if bars is not None else BARS_DIRS))
    return f"{','.join(names)}\n" + report(fills, load_excluded(folder), prior, book)
