"""Getting bars into the data folder: from the running backend (real IB
history), or generated (for trying the tooling without IB)."""

import math
import random
import time
import zlib
from datetime import date, datetime, timedelta

import httpx

from app.core.market_calendar import NY, RTH_OPEN, is_trading_day, rth_close
from backtest.bars import DataStore, parse_bars
from backtest.daily.engine import classify_move

CHUNK_DAYS = 5  # trading days of 1-minute bars per IB request
# IB sometimes answers a history page with nothing (a timeout, a page ending on
# a weekend or holiday). Ending a symbol there silently dropped 8 months of
# SOXS (2026-11-26), so an empty page is asked again, then the page end steps
# back a week, before the symbol is given up.
EMPTY_RETRIES = 2  # asks again with the same end
EMPTY_STEPS = 3  # then steps the end back a week, this many times in a row
RETRY_PAUSE = 3.0  # seconds between the asks
# store.save rewrites the symbol's whole file (measured 12 s per save at 3,000 days of 1-minute
# bars held, 0.4 s at 100): pages are kept in memory and saved this many at a time, and when the
# symbol ends (an interrupted fetch loses at most this many pages, re-fetched by the next run)
SAVE_EVERY_PAGES = 20
# IB answers a daily request that reaches back before a symbol's history starts (a new
# listing) with no bars at all, not with the bars it has: CLBK's "1 Y" came back empty in
# each after-close scan fetch (12-2026), though "30 D" has bars from 2026-10-30. An empty answer
# (not an error) is asked again over each of these spans shorter than the one asked.
DAILY_FALLBACK = ("6 M", "3 M", "1 M", "2 W")
_SPAN_DAYS = {"Y": 365, "M": 30, "W": 7, "D": 1}


def _span_days(duration: str) -> int | None:
    """An IB duration ("2 Y", "30 D") in calendar days; None for any other unit."""
    count, _, unit = duration.strip().partition(" ")
    return int(count) * _SPAN_DAYS[unit] if count.isdigit() and unit in _SPAN_DAYS else None


def _sessions_to_ask(store: DataStore, symbol: str, end: date, quotes: bool) -> int:
    """How many trading days up to ``end`` an update has to ask for (at most CHUNK_DAYS).

    From the last day every kind has, that day included: the evening fetch runs while the
    after-hours session still trades, so the last stored day is an unfinished one. And one day
    more: with an end at midnight IB counts the night session that began at 21:00 as a day
    ("2 D" to 12-30 starts on 12-29 at 21:00). All of CHUNK_DAYS when one of the days before
    the last one is missing in a kind."""
    window, day = [], end
    while len(window) < CHUNK_DAYS:
        if is_trading_day(day):
            window.append(day)
        day -= timedelta(days=1)
    since = datetime.combine(window[-1], datetime.min.time(), NY).timestamp()
    held = None
    for kind in ("1min", "1min_bidask") if quotes else ("1min",):
        stamps = (
            datetime.fromtimestamp(b.ts, NY) for b in store.raw(symbol, kind) if b.ts >= since
        )
        # a bar after 20:00 belongs to the next day's session: it doesn't make its own day a held one
        days = {t.date() for t in stamps if 4 <= t.hour < 20}
        held = days if held is None else held & days
    have = [d in (held or ()) for d in window]  # newest day first
    if True not in have:
        return CHUNK_DAYS
    last = have.index(True)
    return min(last + 2, CHUNK_DAYS) if all(have[last:]) else CHUNK_DAYS


def _rescaled(store: DataStore, symbol: str, rows: list[dict]) -> bool:
    """Do the minutes stored already come back at another price (IB adjusts a stock's past bars
    after a split)? Then a short update would leave two price scales in the days before it."""
    held = {b.ts: b.close for b in store.raw(symbol)}
    ratios = sorted(
        b.close / held[b.ts] for b in parse_bars(rows) if held.get(b.ts) and b.close > 0
    )
    return bool(ratios) and abs(ratios[len(ratios) // 2] - 1) > 0.005  # a 5% stock dividend: 4.8%


def fetch(
    store: DataStore,
    backend_url: str,
    symbols: list[str],
    days: int,
    ext_hours: bool = False,
    daily: str | None = None,
    adjusted: bool = False,
    scanner: bool = False,
    indexes: list[str] | None = None,
    index_exchange: str = "CBOE",
    end: date | None = None,
    quotes: bool = False,
    update: bool = False,
    say=print,
    transport: httpx.BaseTransport | None = None,
) -> list[str]:
    """Pull 1-minute bars for the last ``days`` trading days up to ``end``
    (default: now; paging back with
    the history endpoint's ``end``; ``quotes``: the same minutes' bid/ask bars
    too, so the simulator quotes real spreads), contract facts, and optionally daily bars
    (``daily``: an IB duration such as "2 Y"; ``adjusted``: dividend-adjusted
    daily bars, so multi-day signals see total return) and today's scanner list.

    ``indexes`` (e.g. VIX, VIX3M, VIX9D on ``index_exchange``): daily bars
    only, over ``daily``, saved like a stock's, for strategies that read an
    index as a signal. Index closes aren't adjusted (there is nothing to
    adjust) and carry no volume.

    ``update`` (for one page, ``days`` <= CHUNK_DAYS): ask only from the last day the store holds
    (``_sessions_to_ask``); the store ends up with the same bars as after the whole page.

    Returns what is incomplete: one line per symbol whose 1-minute walk stopped on a backend
    error (with the arguments that resume it) or whose daily bars failed; empty = all done."""
    incomplete: list[str] = []
    with httpx.Client(base_url=backend_url, timeout=90.0, transport=transport) as http:

        def get(path: str, **params):
            try:
                r = http.get(path, params=params)
                body = r.json()
            except (httpx.HTTPError, ValueError) as e:
                return None, str(e)
            if r.status_code >= 400 or not body.get("success"):
                return None, str(body.get("detail") or f"HTTP {r.status_code}")
            return body["data"], None

        symbols = list(dict.fromkeys(s.upper() for s in symbols))
        if scanner:
            listed: list[str] = []
            for name in ("top-trade-rate", "most-active"):
                data, error = get(f"/watchlist/{name}", limit=50)
                if error:
                    say(f"scanner {name}: {error}")
                else:
                    listed += data.get("symbols", [])
            listed = list(dict.fromkeys(listed))
            if listed:
                today = datetime.now(NY).date()
                store.write_json(listed, "scanner", f"{today}.json")
                say(f"scanner: saved {len(listed)} symbols for {today}")
            symbols = list(dict.fromkeys(symbols + listed))

        for symbol in dict.fromkeys(s.upper() for s in indexes or []):
            if not daily:
                say(f"{symbol}: an index needs --daily (only daily bars are fetched)")
                continue
            rows, error = get(
                f"/market/history/{symbol}",
                bar_size="1 day",
                duration=daily,
                use_rth="true",
                index=index_exchange,
            )
            if rows:
                store.save(symbol, rows, "1day")
                say(
                    f"{symbol}: {len(rows)} daily index bars, {rows[0]['date']}..{rows[-1]['date']}"
                )
            else:
                say(f"{symbol} index: {error or 'no bars'}")

        contracts = store._json("contracts.json") or {}
        last = end
        for symbol in symbols:
            end, got, pages, misses = last, 0, 0, 0
            pending: dict[str, list[dict]] = {"1min": [], "1min_bidask": []}
            span = CHUNK_DAYS
            if update and days <= CHUNK_DAYS:
                span = _sessions_to_ask(store, symbol, end or datetime.now(NY).date(), quotes)
            while pages < math.ceil(days / CHUNK_DAYS):
                params = {
                    "bar_size": "1 min",
                    "duration": f"{span} D",
                    "use_rth": "false" if ext_hours else "true",
                }
                if end:
                    params["end"] = str(end)
                for attempt in range(EMPTY_RETRIES + 1):
                    rows, error = get(f"/market/history/{symbol}", **params)
                    if rows:
                        break
                    if attempt < EMPTY_RETRIES:
                        time.sleep(RETRY_PAUSE)
                if not rows and error:
                    # The backend failed (e.g. a 504: IB's history farm didn't answer), which
                    # is not "no bars up to here": stepping back would leave a hole.
                    stop = params.get("end", "now")
                    left = max(1, days - pages * CHUNK_DAYS)
                    resume = f"--symbols {symbol} --end {stop} --days {left}"
                    say(f"{symbol}: {error}; stopped at {stop} (resume: {resume})")
                    incomplete.append(
                        f"{symbol}: 1-minute bars stopped at {stop}; resume: {resume}"
                    )
                    break
                if not rows:
                    misses += 1
                    if misses > EMPTY_STEPS:
                        say(f"{symbol}: {error or 'no more bars'}")
                        break
                    span = CHUNK_DAYS
                    end = (end or datetime.now(NY).date()) - timedelta(days=7)
                    say(f"{symbol}: nothing up to {params.get('end', 'now')}; trying up to {end}")
                    continue
                if span < CHUNK_DAYS and _rescaled(store, symbol, rows):
                    say(f"{symbol}: stored minutes have another price now (a split?): whole page")
                    span = CHUNK_DAYS
                    continue
                misses = 0
                pages += 1
                pending["1min"] += rows
                if quotes:
                    # asked again like the bars: one IB timeout left a page of minutes with
                    # trades but no quotes, reported only in the log (12-14: 16 TLT pages)
                    for attempt in range(EMPTY_RETRIES + 1):
                        real, error = get(f"/market/history/{symbol}", quotes="true", **params)
                        if real:
                            break
                        if attempt < EMPTY_RETRIES:
                            time.sleep(RETRY_PAUSE)
                    if real:
                        pending["1min_bidask"] += real
                    else:
                        say(f"{symbol} quotes: {error or 'no bars'}")
                        if error:
                            page_end = params.get("end") or str(datetime.now(NY).date())
                            incomplete.append(
                                f"{symbol}: no quotes for the {CHUNK_DAYS} trading days to "
                                f"{page_end}; refill: --symbols {symbol} --end {page_end} "
                                f"--days {CHUNK_DAYS} --quotes"
                            )
                first = datetime.fromisoformat(str(rows[0]["date"]))
                end = first.date() - timedelta(days=1)
                if pages % SAVE_EVERY_PAGES == 0:
                    got = _save_pending(store, symbol, pending) or got
            got = _save_pending(store, symbol, pending) or got
            if daily:
                extra = {"adjusted": "true"} if adjusted else {}
                asked = _span_days(daily)
                spans = [daily] + [
                    s for s in DAILY_FALLBACK if asked and (_span_days(s) or 0) < asked
                ]
                for span in spans:
                    rows, error = get(
                        f"/market/history/{symbol}",
                        bar_size="1 day",
                        duration=span,
                        use_rth="true",
                        **extra,
                    )
                    if rows or error:
                        break
                if rows and span != daily:
                    say(
                        f"{symbol} daily: none over {daily} (a new listing?), {len(rows)} over {span}"
                    )
                if rows:
                    store.save(symbol, rows, "1day")
                    closes = [float(r["close"]) for r in rows]
                    stamps = [str(r["date"])[:10] for r in rows]
                    jumps = [
                        f"{stamps[i]} x{closes[i] / closes[i - 1]:.2f} {classify_move(closes, i)}"
                        for i in range(1, len(closes))
                        if closes[i - 1] > 0 and not 0.4 <= closes[i] / closes[i - 1] <= 2.0
                    ]
                    if jumps:
                        say(
                            f"{symbol} daily: check {', '.join(jumps)} "
                            "(split IB didn't adjust, bad bar, or a reused ticker?)"
                        )
                else:
                    say(f"{symbol} daily: {error or 'no bars'}")
                    incomplete.append(f"{symbol}: daily bars failed ({error or 'no bars'})")
            info, _ = get(f"/market/contract/{symbol}")
            if info:
                contracts[symbol] = info
            say(f"{symbol}: {got} one-minute bars stored")
        store.write_json(contracts, "contracts.json")
    return incomplete


def _save_pending(store: DataStore, symbol: str, pending: dict[str, list[dict]]) -> int | None:
    """Save the pages held for ``symbol`` (each kind in one write) and empty them; returns the
    symbol's 1-minute bar count when 1-minute rows were saved, else None."""
    count = None
    for kind, held in pending.items():
        if held:
            n = store.save(symbol, held, kind)
            count = n if kind == "1min" else count
            held.clear()
    return count


def generate(
    store: DataStore, symbols: list[str], days: int, end: date, seed: int = 1, say=print
) -> None:
    """Random-walk 1-minute RTH bars (and matching daily bars a year back) —
    made-up prices for exercising the backtester, not for tuning anything."""
    wanted, day = [], end
    while len(wanted) < days:
        if is_trading_day(day):
            wanted.append(day)
        day -= timedelta(days=1)
    wanted.reverse()
    for symbol in symbols:
        rng = random.Random(zlib.crc32(f"{seed}:{symbol}".encode()))
        price = rng.uniform(20, 300)
        vol = rng.uniform(0.0006, 0.0016)  # per-minute volatility
        base_volume = rng.uniform(2e4, 2e5)
        daily, when = [], wanted[0] - timedelta(days=365)
        history = price * rng.uniform(0.7, 1.1)
        while when < wanted[0]:  # daily bars before the first intraday day
            if is_trading_day(when):
                close = history * math.exp(rng.gauss(0.0003, 0.015))
                daily.append(_row(str(when), history, close, rng, 0.006, base_volume * 390))
                history = close
            when += timedelta(days=1)
        price = history
        rows = []
        for day in wanted:
            open_at = datetime.combine(day, RTH_OPEN, NY)
            minutes = int(
                (datetime.combine(day, rth_close(day), NY) - open_at).total_seconds() // 60
            )
            price *= math.exp(rng.gauss(0, 0.004))  # overnight gap
            drift = rng.gauss(0, vol / 6)  # some days trend
            first = price
            for m in range(minutes):
                # Volatility and volume are U-shaped across the session.
                u = 1.0 + 1.5 * (abs(m - minutes / 2) / (minutes / 2)) ** 2
                close = price * math.exp(drift + rng.gauss(0, vol * math.sqrt(u)))
                volume = base_volume * u * rng.lognormvariate(0, 0.5)
                stamp = str(open_at + timedelta(minutes=m))
                rows.append(_row(stamp, price, close, rng, vol * 0.6, volume))
                price = close
            day_rows = rows[-minutes:]
            daily.append(
                {
                    "date": str(day),
                    "open": first,
                    "high": max(r["high"] for r in day_rows),
                    "low": min(r["low"] for r in day_rows),
                    "close": price,
                    "volume": sum(r["volume"] for r in day_rows),
                }
            )
        store.save(symbol, rows)
        store.save(symbol, daily, "1day")
        say(f"{symbol}: generated {len(rows)} one-minute bars over {len(wanted)} day(s)")


def _row(stamp: str, open_: float, close: float, rng: random.Random, wick: float, volume: float):
    high = max(open_, close) * (1 + abs(rng.gauss(0, wick)))
    low = min(open_, close) * (1 - abs(rng.gauss(0, wick)))
    return {
        "date": stamp,
        "open": round(open_, 2),
        "high": round(max(high, open_, close) + 0.004, 2),
        "low": round(max(0.01, min(low, open_, close) - 0.004), 2),
        "close": round(close, 2),
        "volume": round(volume),
    }
