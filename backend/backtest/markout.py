"""Markouts: where the mid went after each real stock order filled (``python -m backtest markout``).

``execq`` measures an order against the mid it was sent into (what the fill cost). A markout
measures it against the mid ``h`` seconds *after* it filled, signed by the order's side:

    markout_h = side x (mid(t + h) - fill price) / fill price, in bp

so a buy whose mid rises after the fill marks out positive. At small ``h`` it is minus the
half-spread paid plus the move that followed; a fill that keeps marking out negative is trading
against better-informed flow (adverse selection), one that turns positive caught a real move. It is
the per-order diagnostic of *why* fills lose, apart from where the exit happened.

``drift`` takes the spread out: side x (mid(t + h) - mid0) / mid0, where ``mid0`` is a quote known at
the fill, never the fill's own 5-second bar (a stop fires inside a fast move, whose bar average still
holds the quotes from before it): the order's arrival quote (market / limit orders, ``execq``), else the
quote when a stop filled (``stopBid`` / ``stopAsk``) if ``execq`` uses it (``stop_quote`` "used": not
stale, mid within 0.5% of the fill; a quote older than the move, e.g. 156 bp from a fill 1.4 bp past its
stop, would book the move as cost), else the bar *before* the fill's. The source is counted per group,
with what the fill paid against it.

Mid = the average bid / ask of IB's 5-second BID_ASK bar holding ``t + h`` (open = average bid,
close = average ask): ``backtest/data/markout_5s`` (``markout fetch``), else ``ttr_5s`` (``exits
fetch``, top trade rate's trade windows). One row per order (fills merged, first fill's time; IB
stamps fills to the second), split by owner (``orderRef``), leg (open / close: IB booked realized
P&L on a fill) and session at the first fill (RTH / EXT / OVERNIGHT: spreads and moves differ by
session, so they are never pooled). No bar = not measured: each horizon reports its coverage.

A cell's t is over days, not orders: the orders of one day share its market, so their markouts move
together and a t over orders overstates the evidence. t = the mean of the daily means over its
standard error across days, shown with at least MIN_DAYS days; a cell needs MIN_N orders.
Its mean is that same mean of the daily means, so the mean and its t never disagree in sign.
"""

from __future__ import annotations

import math
import os
import statistics
import time as _time
from datetime import datetime, timedelta

from app.core.market_calendar import NY

from . import DATA_DIR, columnar
from .execq import order_rows
from .fees import load_day
from .scorecard import EXECUTIONS_DIR, load_excluded

HORIZONS = (5, 15, 30, 60, 300, 900)
MIN_N = 10  # orders a cell needs before it shows a mean
MIN_DAYS = 3  # days a cell needs before it shows a t
BAR_S = 5
LEAD_S = 30  # fetched before the first fill (the mid at the fill itself)


class MidBook:
    """Mid at a moment from saved 5-second BID_ASK bars, first folder that has the symbol-day."""

    def __init__(self, dirs: list[str]) -> None:
        self.dirs = dirs
        self._cache: dict[tuple[str, str], dict[int, float]] = {}

    def _bars(self, day: str, symbol: str) -> dict[int, float]:
        key = (day, symbol)
        if key not in self._cache:
            mids: dict[int, float] = {}
            for d in self.dirs:
                p = os.path.join(d, day, f"{symbol}_bid_ask.csv")
                if not columnar.exists(p):
                    continue
                for r in columnar.dict_rows(p):
                    start = int(datetime.fromisoformat(r["date"]).timestamp())
                    bid, ask = float(r["open"]), float(r["close"])
                    if bid > 0 and ask >= bid:
                        mids.setdefault(start, (bid + ask) / 2)
            self._cache[key] = mids
        return self._cache[key]

    def mid(self, symbol: str, t: float) -> float | None:
        day = datetime.fromtimestamp(t, NY).date().isoformat()
        start = int(t) - int(t) % BAR_S
        return self._bars(day, symbol).get(start)


def _mid0(r: dict, book: MidBook) -> tuple[float | None, str]:
    """(a mid known at the fill, its source): arrival, stop, bar_before, or (None, "none")."""
    if r.get("status") == "measured" and r.get("bid") and r.get("ask"):
        return (r["bid"] + r["ask"]) / 2, "arrival"
    bid, ask = r.get("stop_bid"), r.get("stop_ask")
    if r.get("stop_quote") == "used" and bid and ask and ask >= bid:
        return (bid + ask) / 2, "stop"
    m = book.mid(r["symbol"], r["t"] - BAR_S)
    return (m, "bar_before") if m is not None else (None, "none")


def measure(rows: list[dict], book: MidBook, horizons=HORIZONS) -> list[dict]:
    """Each order row gains ``mk`` and ``drift`` = {h: bp or None}, ``mid0`` / ``mid0_source`` and
    ``paid`` = side x (fill - mid0) / mid0 in bp (positive = paid above the mid)."""
    for r in rows:
        side, price, t = r.get("side"), r.get("price"), r.get("t")
        r["mk"] = {h: None for h in horizons}
        r["drift"] = {h: None for h in horizons}
        r["mid0"], r["mid0_source"], r["paid"] = None, "none", None
        if side is None or not price or t is None:
            continue
        r["mid0"], r["mid0_source"] = _mid0(r, book)
        if r["mid0"]:
            r["paid"] = side * (price - r["mid0"]) / r["mid0"] * 1e4
        for h in horizons:
            m = book.mid(r["symbol"], t + h)
            if m is not None:
                r["mk"][h] = side * (m - price) / price * 1e4
                if r["mid0"]:
                    r["drift"][h] = side * (m - r["mid0"]) / r["mid0"] * 1e4
    return rows


def _day(r: dict) -> str:
    return datetime.fromtimestamp(r["t"], NY).date().isoformat()


def _stats(pairs: list[tuple[str, float]]) -> tuple[float, float | None, int]:
    """(mean of the daily means, t over days, days) of (day, value) pairs; t is None under MIN_DAYS
    days or when the daily means don't vary. The mean is the one the t tests: a mean over orders
    weights a busy day more, so on uneven days it could take the other sign from its t."""
    by_day: dict[str, list[float]] = {}
    for d, v in pairs:
        by_day.setdefault(d, []).append(v)
    means = [statistics.fmean(v) for v in by_day.values()]
    mean = statistics.fmean(means)
    t = None
    if len(means) >= MIN_DAYS:
        sd = statistics.stdev(means)
        t = statistics.fmean(means) / (sd / math.sqrt(len(means))) if sd > 0 else None
    return mean, t, len(means)


def _group(r: dict) -> str:
    """owner leg session, and ``stop`` for an order a stop filled (``stopOrderType`` on a fill, saved from
    2026-12-07): a stop fires into a move, so its markout is a different question from a chosen exit's."""
    stop = " stop" if r.get("stop") else ""
    return f"{r['owner'].removeprefix('algo:')} {r['leg']}{stop} {r.get('session') or '?'}"


TITLES = {
    "mk": "markout = side x (mid(t+h) - fill) / fill: what the fill was worth h later (spread paid included)",
    "drift": "drift = side x (mid(t+h) - mid(t)) / mid(t): the move after the fill, its spread left out",
}


def report(rows: list[dict], horizons=HORIZONS, min_n: int = MIN_N) -> str:
    """Per owner x leg x session and horizon: mean bp (t over days) [orders / days measured], for
    the markout and for the drift; owners with nothing measured are counted at the end."""
    groups: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("side") is not None:
            groups.setdefault(_group(r), []).append(r)
    measured = {
        g: rs
        for g, rs in groups.items()
        if any(v is not None for r in rs for v in r["mk"].values())
    }
    head = "".join(f"{f'{h}s':>20}" for h in horizons)
    out = []
    for key, title in TITLES.items():
        out += [
            title,
            "  bp per order; cell = mean of the daily means (its t over days) [orders/days measured]",
            f"{'owner leg session':34}{'orders':>7}{head}",
        ]
        out += _table(measured, key, horizons, min_n)
        out.append("")
    out += [
        "paid at the fill = side x (fill - mid0) / mid0, bp, by where mid0 came from",
        f"{'owner leg session':34}{'arrival':>18}{'stop':>18}{'bar_before':>18}",
    ]
    for name in sorted(measured, key=lambda g: (-len(measured[g]), g)):
        cells = []
        for src in ("arrival", "stop", "bar_before"):
            v = [
                r["paid"]
                for r in measured[name]
                if r["mid0_source"] == src and r["paid"] is not None
            ]
            cells.append((f"{statistics.fmean(v):+7.1f} [{len(v)}]" if v else "- [0]").rjust(18))
        out.append(f"{name[:34]:34}{''.join(cells)}")
    out.append("")
    rest = {g: len(rs) for g, rs in groups.items() if g not in measured}
    if rest:
        out.append(
            "no quotes after the fill (markout fetch): "
            + ", ".join(f"{g} {n}" for g, n in sorted(rest.items()))
        )
    out.append(
        f"orders with a side: {sum(len(v) for v in groups.values())}; '-' = fewer than {min_n} measured;"
        f" t over days, n/a under {MIN_DAYS} days"
    )
    out.append(
        "a t over d days has d - 1 degrees of freedom: |t| >= 4.30 (3 days), 3.18 (4), 2.78 (5),"
        " 2.26 (10) for 5% two-sided"
    )
    return "\n".join(out)


def _table(groups: dict[str, list[dict]], key: str, horizons, min_n: int) -> list[str]:
    out = []
    for name in sorted(groups, key=lambda g: (-len(groups[g]), g)):
        rs = groups[name]
        cells = []
        for h in horizons:
            v = [(_day(r), r[key][h]) for r in rs if r[key][h] is not None]
            if len(v) < min_n:
                cells.append(f"{'-':>12}[{len(v)}]".rjust(20))
                continue
            mean, t, days = _stats(v)
            tt = f"{t:+.1f}" if t is not None else "n/a"
            cells.append(f"{mean:+7.1f}({tt})[{len(v)}/{days}d]".rjust(20))
        out.append(f"{name[:34]:34}{len(rs):>7}{''.join(cells)}")
    return out


def load(days: list[str], folder: str = EXECUTIONS_DIR) -> list[dict]:
    """Order rows of the saved days, e2e / probe fills left out (``excluded.json``)."""
    excluded = load_excluded(folder)
    rows = []
    for d in days:
        _, fills = load_day(d, folder)
        kept = [f for f in fills if str(f.get("execId")) not in excluded]
        by_exec = {str(f.get("execId")): f for f in kept}
        for r in order_rows(kept):
            stop = next(
                (by_exec[e] for e in r["exec_ids"] if by_exec[e].get("stopBid") is not None), None
            )
            r["stop_bid"] = stop.get("stopBid") if stop else None
            r["stop_ask"] = stop.get("stopAsk") if stop else None
            r["stop"] = any(by_exec[e].get("stopOrderType") for e in r["exec_ids"])
            rows.append(r)
    return rows


def saved_days(folder: str = EXECUTIONS_DIR) -> list[str]:
    return sorted(f[:-5] for f in os.listdir(folder) if f.endswith(".json") and f[:4].isdigit())


def quote_dirs(data: str = DATA_DIR) -> list[str]:
    """Where the 5-second BID_ASK bars are read from, in order: markout's own, then top trade rate's."""
    return [os.path.join(data, "markout_5s"), os.path.join(data, "ttr_5s")]


def main(days: list[str], folder: str = EXECUTIONS_DIR, data: str = DATA_DIR) -> str:
    days = days or saved_days(folder)[-1:]
    rows = measure(load(days, folder), MidBook(quote_dirs(data)))
    return f"markouts {', '.join(days)}\n" + report(rows)


# --- fetch ---


def fetch_windows(rows: list[dict], book: MidBook, horizons=HORIZONS) -> dict:
    """{(day, symbol): [(start, end)]} New York datetimes: each order's fill - LEAD_S .. + the
    longest horizon, for orders whose horizons aren't all in the saved bars yet; merged."""
    longest = max(horizons)
    out: dict = {}
    for r in rows:
        t = r.get("t")
        if t is None or r.get("side") is None:
            continue
        if all(book.mid(r["symbol"], t + h) is not None for h in (0, *horizons)):
            continue
        a = datetime.fromtimestamp(t - LEAD_S, NY)
        b = datetime.fromtimestamp(t + longest + BAR_S, NY)
        out.setdefault((a.date().isoformat(), r["symbol"]), []).append([a, b])
    for key, spans in out.items():
        spans.sort()
        merged = [spans[0]]
        for a, b in spans[1:]:
            if a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        out[key] = [tuple(s) for s in merged]
    return out


def fetch_requests(windows: dict) -> list[tuple[str, str, datetime]]:
    """(day, symbol, end) per request of at most one hour (IB's limit for 5-second bars)."""
    out = []
    for (day, sym), spans in sorted(windows.items()):
        for a, b in spans:
            end = b
            while end > a:
                out.append((day, sym, end))
                end -= timedelta(hours=1)
    return out


def _save(path: str, bars: list[dict]) -> None:
    fields = ["date", "open", "high", "low", "close", "volume"]
    rows = {r["date"]: r for r in columnar.dict_rows(path)} if columnar.exists(path) else {}
    for b in bars:
        rows[str(b["date"])] = {k: b[k] for k in fields}
    columnar.write_rows(path, fields, (rows[k] for k in sorted(rows)))


def fetch(
    days: list[str],
    backend: str,
    folder: str = EXECUTIONS_DIR,
    data: str = DATA_DIR,
    spacing: float = 11.0,
    dry: bool = False,
    say=print,
) -> int:
    """5-second BID_ASK bars around every order of the days, via the backend (all sessions; IB
    pacing for bars of 30 s or less: under 60 requests per 10 minutes, so ``spacing`` apart)."""
    rows = load(days, folder)
    out_dir = quote_dirs(data)[0]
    reqs = fetch_requests(fetch_windows(rows, MidBook(quote_dirs(data))))
    say(f"{len(reqs)} requests (~{len(reqs) * spacing / 60:.0f} min)")
    if dry:
        return len(reqs)
    import httpx

    with httpx.Client(base_url=backend, timeout=120) as http:
        for n, (day, sym, end) in enumerate(reqs, 1):
            params = {
                "bar_size": "5 secs",
                "duration": "3600 S",
                "end": end.strftime("%Y-%m-%dT%H:%M:%S"),
                "use_rth": "false",
                "quotes": "true",
            }
            try:
                body = http.get(f"/market/history/{sym}", params=params).json()
                data = body.get("data") if body.get("success") else None
                bars = data["bars"] if isinstance(data, dict) else data
                if bars:
                    _save(os.path.join(out_dir, day, f"{sym}_bid_ask.csv"), bars)
                say(f"{n}/{len(reqs)} {day} {sym} {end:%H:%M} {len(bars or [])}")
            except Exception as e:  # one failed window must not stop the rest
                say(f"{n}/{len(reqs)} {day} {sym} {end:%H:%M} failed: {e}")
            if n < len(reqs):
                _time.sleep(spacing)
    return len(reqs)
