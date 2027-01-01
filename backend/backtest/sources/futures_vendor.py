"""Long futures history from a vendor (Databento, dataset GLBX.MDP3): download and build series.

IB keeps about two years of expired contracts (``futures_data.py``); Databento has CME's feed from
2010-06. Files, in ``backtest/data/futures_databento/`` (the vendor's data is licensed to its buyer:
never commit it)::

    ohlcv-1d.csv.zst     every contract's and spread's daily bar (UTC days)
    statistics.csv.zst   the exchange's statistics, of which only settlements are read
    definition.parquet   symbol -> last trade date, sampled on the first weekday of each month
    settle.parquet       the outrights' final settlement by trading day (made from statistics)

``python -m backtest.sources.futures_vendor download ES,GC,...`` needs ``DATABENTO_API_KEY`` in ``.env`` and
spends credit: everything still to buy is quoted first, and nothing is bought when the total is over
``--max-usd``. A file already there is kept; ``request.json`` says which markets and end date the
folder's files were bought for, and another market is refused there.

A symbol such as ESM0 names a different contract every ten years, so a row belongs to the contract of
that symbol with the first last-trade date on or after the row's day. ``series`` then hands the
contracts to ``futures_data.stitch``: the same roll rule and back-adjustment as IB's history, with a
day's close = the settlement (the bar's close where there is none, counted).
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
import time
from collections.abc import Iterable, Iterator
from compression import zstd
from datetime import date, timedelta

import httpx

from app.core.market import futures as fut
from backtest import columnar
from backtest.sources.futures_data import Stitched, stitch

# Not under FUTURES_DIR: the backup packs a folder into one archive, rebuilt on any change, and the
# futures shadow changes that one every weekday
VENDOR_DIR = "backtest/data/futures_databento"
API = "https://hist.databento.com/v0/"
DATASET = "GLBX.MDP3"
START = date(2010, 6, 6)  # the dataset's first day
SETTLEMENT = "3"  # stat_type
SCHEMAS = ("ohlcv-1d", "statistics")
TRIES, RETRY_SECONDS = 5, 5.0


CONTRACT = re.compile(r"(.+)[FGHJKMNQUVXZ]\d\d?")  # a single contract: not a spread


def outright(symbol: str, roots: Iterable[str]) -> str | None:
    """The root of a single contract's symbol (ESM0 -> ES); None for spreads and other roots.
    A contract listed while its one-digit symbol was still in use carries two (NGN25)."""
    m = CONTRACT.fullmatch(symbol)
    return m[1] if m and m[1] in set(roots) else None


def read_zst(path: str) -> Iterator[dict[str, str]]:
    with zstd.open(path, "rt", newline="") as f:
        yield from csv.DictReader(f)


def merge_expiries(rows: Iterable[tuple[str, date]]) -> dict[str, list[date]]:
    """Symbol -> the last trade dates of its contracts, from (symbol, expiry) samples in the order
    they were taken. Dates of one symbol within 60 days are one contract whose date moved (the later
    sample wins); ten years apart they are two."""
    out: dict[str, list[date]] = {}
    for symbol, expiry in rows:
        dates = out.setdefault(symbol, [])
        dates[:] = [d for d in dates if abs((d - expiry).days) > 60] + [expiry]
        dates.sort()
    return out


def expiry_of(expiries: dict[str, list[date]], symbol: str, day: date) -> date | None:
    return next((e for e in expiries.get(symbol, []) if e >= day), None)


def settlements(rows: Iterable[dict[str, str]], roots: Iterable[str]) -> dict[tuple, float]:
    """(symbol, trading day) -> the last settlement published for it (a preliminary one comes
    first). Messages without a trading day (the feed's opening load) are left out."""
    roots, out, at = set(roots), {}, {}
    for r in rows:
        if r["stat_type"] != SETTLEMENT or not r["ts_ref"] or not r["price"]:
            continue
        if not outright(r["symbol"], roots):
            continue
        key = (r["symbol"], r["ts_ref"][:10])
        if r["ts_event"] >= at.get(key, ""):
            at[key], out[key] = r["ts_event"], float(r["price"])
    return out


def contract_bars(
    bar_rows: Iterable[dict[str, str]],
    settle: dict[tuple, float],
    expiries: dict[str, list[date]],
    root: str,
) -> tuple[list[fut.FutureContract], dict[str, dict[str, dict]], int]:
    """``root``'s contracts and their weekday bars in ``stitch``'s form, and how many days had a bar
    but no settlement. A day with a settlement and no trade is a bar at that price, volume 0.
    ``local_symbol`` is "<expiry year>:<symbol>", unique over the decades."""
    raw: dict[tuple[str, str], dict] = {}
    for r in bar_rows:
        if outright(r["symbol"], (root,)):
            raw[(r["symbol"], r["ts_event"][:10])] = r
    keys = set(raw) | {k for k in settle if outright(k[0], (root,))}
    chain: dict[str, fut.FutureContract] = {}
    bars: dict[str, dict[str, dict]] = {}
    unsettled = 0
    for symbol, day in sorted(keys):
        d = date.fromisoformat(day)
        expiry = expiry_of(expiries, symbol, d)
        if d.weekday() >= 5 or expiry is None:
            continue
        # one digit of year, so that NGN25 reads as an N contract like any other (month_code)
        local = f"{expiry.year}:{symbol[: len(root) + 1]}{symbol[-1]}"
        if local not in chain:
            chain[local] = fut.FutureContract(
                len(chain) + 1, root, local, expiry, 1.0, 0.0, "", root
            )
        bar, price = raw.get((symbol, day)), settle.get((symbol, day))
        if price is None:
            price, unsettled = float(bar["close"]), unsettled + 1  # type: ignore[index]
        bars.setdefault(local, {})[day] = {
            "open": float(bar["open"]) if bar else price,
            "high": float(bar["high"]) if bar else price,
            "low": float(bar["low"]) if bar else price,
            "close": price,
            "volume": float(bar["volume"]) if bar else 0.0,
        }
    return sorted(chain.values(), key=lambda c: c.expiry), bars, unsettled


def load_expiries(folder: str = VENDOR_DIR) -> dict[str, list[date]]:
    rows = columnar.dict_rows(os.path.join(folder, "definition.csv"))
    return merge_expiries((r["symbol"], date.fromisoformat(r["expiry"])) for r in rows)


def load_settlements(roots: list[str], folder: str = VENDOR_DIR) -> dict[tuple, float]:
    """From settle.parquet, made from the statistics file (minutes) on the first call, and again when
    a market is asked for that it doesn't hold."""
    path = os.path.join(folder, "settle.csv")
    held = [r["symbol"] for r in columnar.dict_rows(path)] if columnar.exists(path) else []
    missing = [r for r in roots if not any(outright(s, (r,)) for s in held)]
    if missing:
        have = {m[1] for s in held if (m := CONTRACT.fullmatch(s))}
        found = settlements(read_zst(os.path.join(folder, "statistics.csv.zst")), have | set(roots))
        columnar.write_rows(
            path,
            ["symbol", "date", "settle"],
            [{"symbol": s, "date": d, "settle": p} for (s, d), p in sorted(found.items())],
        )
    return {(r["symbol"], r["date"]): float(r["settle"]) for r in columnar.dict_rows(path)}


def series(
    markets: list[fut.Market], folder: str = VENDOR_DIR
) -> dict[str, tuple[Stitched, dict[str, dict[str, dict]], int]]:
    """Root -> (stitched series, the contracts' bars, days without a settlement) for each market,
    whose ``symbol`` is the vendor's root (ES, GC, ...)."""
    expiries = load_expiries(folder)
    settle = load_settlements([m.symbol for m in markets], folder)
    bar_rows = list(read_zst(os.path.join(folder, "ohlcv-1d.csv.zst")))
    out = {}
    for m in markets:
        chain, bars, unsettled = contract_bars(bar_rows, settle, expiries, m.symbol)
        out[m.root] = (stitch(m, chain, bars), bars, unsettled)
    return out


# --- download ---


def api_key(env_file: str) -> str:
    key = os.environ.get("DATABENTO_API_KEY", "")
    if not key and os.path.exists(env_file):
        with open(env_file) as f:
            m = re.search(
                r"(?m)^\s*(?:export )?DATABENTO_API_KEY\s*=\s*['\"]?([^'\"\s#]+)", f.read()
            )
        key = m[1] if m else ""
    if not key:
        raise SystemExit("DATABENTO_API_KEY is not set (.env)")
    return key


def _query(roots: list[str], schema: str, start: date, end: date) -> dict:
    return {
        "dataset": DATASET,
        "symbols": ",".join(f"{r}.FUT" for r in roots),
        "stype_in": "parent",
        "schema": schema,
        "start": start.isoformat(),
        "end": end.isoformat(),
    }


CSV_PARAMS = {"encoding": "csv", "pretty_px": "true", "pretty_ts": "true", "map_symbols": "true"}


def _check(r: httpx.Response, what: str) -> None:
    if r.status_code >= 300:
        r.read()
        raise SystemExit(f"{what}: {r.status_code} {r.text[:300]}")


def _post(client: httpx.Client, path: str, data: dict) -> httpx.Response:
    """A small request, asked again after a dropped connection or a server error: the definitions are
    some 200 of them, and one that fails would lose (and bill again) all those before it. The big
    files are not retried: each attempt is billed."""
    for attempt in range(1, TRIES):
        try:
            r = client.post(API + path, data=data)
            if r.status_code < 500:
                return r
        except httpx.TransportError:
            pass
        time.sleep(RETRY_SECONDS * attempt)
    return client.post(API + path, data=data)


def month_starts(first: date, end: date) -> Iterator[date]:
    """``first``, then the first weekday of each later month before ``end``."""
    day = first
    while day < end:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        yield day
        day = (day.replace(day=1) + timedelta(days=32)).replace(day=1)


def bought(folder: str) -> tuple[set[str], date | None] | None:
    """(markets, end date) of the files in ``folder``; None when there are none. A folder from before
    ``request.json`` names its markets in the definitions."""
    try:
        with open(os.path.join(folder, "request.json")) as f:
            said = json.load(f)
        return set(said["roots"]), date.fromisoformat(said["end"])
    except FileNotFoundError:
        pass
    path = os.path.join(folder, "definition.csv")
    if columnar.exists(path):
        symbols = (r["symbol"] for r in columnar.dict_rows(path))
        return {m[1] for s in symbols if (m := CONTRACT.fullmatch(s))}, None
    if any(os.path.exists(os.path.join(folder, f"{s}.csv.zst")) for s in SCHEMAS):
        raise SystemExit(
            f"{folder}: can't tell which markets these files hold: use an empty folder"
        )
    return None


def download(
    client: httpx.Client,
    roots: list[str],
    end: date,
    folder: str = VENDOR_DIR,
    max_usd: float = 25.0,
    say=print,
) -> None:
    os.makedirs(folder, exist_ok=True)
    have = bought(folder)
    if have:
        markets, saved_end = have
        if other := sorted(set(roots) - markets):
            raise SystemExit(
                f"{folder} holds {','.join(sorted(markets))}, not {','.join(other)}: "
                "use an empty folder, or delete this one and buy all of them"
            )
        roots = sorted(markets)  # what is still missing must match what is there
        if saved_end and saved_end != end:
            say(f"kept: the files here end {saved_end}, not {end}")
            end = saved_end
    files = [s for s in SCHEMAS if not os.path.exists(os.path.join(folder, f"{s}.csv.zst"))]
    definitions = os.path.join(folder, "definition.csv")
    days = [] if columnar.exists(definitions) else list(month_starts(START + timedelta(1), end))

    def price(query: dict, what: str) -> float:
        quote = _post(client, "metadata.get_cost", query)
        _check(quote, f"{what} price")
        return float(quote.text)

    quotes = {s: price(_query(roots, s, START, end), s) for s in files}
    if days:
        quotes["definition"] = sum(
            price(_query(roots, "definition", d, d + timedelta(1)), f"definition {d}") for d in days
        )
    total = sum(quotes.values())
    for what, usd in quotes.items():
        say(f"{what}: USD {usd:.2f}")
    if total > max_usd:
        raise SystemExit(f"USD {total:.2f} is over --max-usd {max_usd:.2f}: nothing bought")
    with open(os.path.join(folder, "request.json"), "w") as f:
        json.dump({"roots": sorted(roots), "end": end.isoformat()}, f)
    for schema in files:
        path = os.path.join(folder, f"{schema}.csv.zst")
        data = {
            **_query(roots, schema, START, end),
            **CSV_PARAMS,
            "stype_out": "instrument_id",
            "compression": "zstd",
        }
        with client.stream("POST", API + "timeseries.get_range", data=data) as r:
            _check(r, schema)
            with open(path + ".part", "wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
        os.replace(path + ".part", path)
    if not days:
        return
    rows = []
    for day in days:
        data = {**_query(roots, "definition", day, day + timedelta(days=1)), **CSV_PARAMS}
        r = _post(client, "timeseries.get_range", data)
        _check(r, f"definition {day}")
        for row in csv.DictReader(io.StringIO(r.text)):
            if row["instrument_class"] == "F" and outright(row["raw_symbol"], roots):
                rows.append({"symbol": row["raw_symbol"], "expiry": row["expiration"][:10]})
    columnar.write_rows(definitions, ["symbol", "expiry"], rows)
    say(f"definition: {len(rows)} rows")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Databento futures history (spends credit)")
    p.add_argument("action", choices=["download"])
    p.add_argument("roots", help="comma-separated CME roots, e.g. ES,RTY,ZN,GC,SI,CL,6E,6A")
    p.add_argument("--end", type=date.fromisoformat, default=date.today() - timedelta(days=3))
    p.add_argument("--max-usd", type=float, default=25.0, help="most the download may cost")
    p.add_argument("--env-file", default="../.env")
    args = p.parse_args(argv)
    with httpx.Client(auth=(api_key(args.env_file), ""), timeout=600) as client:
        download(client, args.roots.split(","), args.end, max_usd=args.max_usd)


if __name__ == "__main__":
    main(sys.argv[1:])
