"""FINRA's short interest counts: ``python -m backtest short-interest`` loads those not there yet.

Two counts a month since the end of 2017 (all listed and OTC stocks, dead ones included), free and without
an account. Each becomes one small Parquet file named by its settlement day: the 15th and the last trading
day of the month, or the trading day before. FINRA may correct a count later; the file keeps what it said
when it was loaded, but the first load of old counts gets them as corrected."""

import calendar
import os
import time
from collections.abc import Callable
from datetime import date, timedelta

import httpx

from app.core.market_calendar import now_ny
from app.services.company.short_interest_service import FOLDER, known_from

SITE = "https://cdn.finra.org"
FILE = "/equity/otcmarket/biweekly/shrt{:%Y%m%d}.csv"
FIRST = date(2017, 12, 29)
BACK = 4  # days a holiday can move a count forward
MISSING = (403, 404)  # how FINRA's site says that there is no such file
FEWEST = 5_000  # rows of a count: fewer is not a count
WHOLE = 0.95  # of the lines must be read


def due(today: date) -> list[date]:
    """The 15th and the last day of each month (moved off weekends) up to today."""
    out, year, month = [], FIRST.year, FIRST.month
    while (year, month) <= (today.year, today.month):
        for day in (15, calendar.monthrange(year, month)[1]):
            d = date(year, month, day)
            d -= timedelta(max(0, d.weekday() - 4))
            if FIRST <= d <= today:
                out.append(d)
        year, month = (year, month + 1) if month < 12 else (year + 1, 1)
    return out


def parse(text: str) -> list[tuple[str, float, float | None, bool]]:
    """[(symbol, shares short, average daily volume, split since the last count)], one row a symbol, sorted. Company names hold
    stray quotation marks, so quotes are taken off by hand: a CSV reader would swallow the lines up
    to the next one."""
    lines = [[c.strip().strip('"') for c in line.split("|")] for line in text.splitlines()]
    at = {name: n for n, name in enumerate(lines[0])}
    symbol_at, short_at, volume_at, split_at = (
        at[c]
        for c in (
            "symbolCode",
            "currentShortPositionQuantity",
            "averageDailyVolumeQuantity",
            "stockSplitFlag",
        )
    )
    out = {}
    for row in lines[1:]:
        if len(row) != len(at):
            continue
        symbol = "".join(c for c in row[symbol_at].upper() if c.isalnum())
        if symbol and row[short_at]:
            volume = float(row[volume_at] or 0) or None
            out[symbol] = (symbol, float(row[short_at]), volume, row[split_at] == "S")
    if len(out) < WHOLE * (len(lines) - 1):
        raise ValueError(f"{len(out)} symbols from {len(lines) - 1} lines")
    return [out[s] for s in sorted(out)]


def update(
    folder: str = FOLDER,
    today: date | None = None,
    transport: httpx.BaseTransport | None = None,
    say: Callable[[str], None] = print,
    pause: float = 0.2,
) -> int:
    """Loads every count that is due and missing; returns how many. One that can't be read doesn't hold up
    the later ones: they are loaded, then it is an error."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    today = today or now_ny().date()
    os.makedirs(folder, exist_ok=True)
    have = {n[:-8] for n in os.listdir(folder) if n.endswith(".parquet")}
    loaded, late, bad = 0, [], []
    with httpx.Client(base_url=SITE, timeout=60, transport=transport) as http:
        for d in due(today):
            days = [d - timedelta(n) for n in range(BACK + 1)]
            if have & {x.isoformat() for x in days}:
                continue
            for day in days:
                if day.weekday() > 4:
                    continue
                time.sleep(pause)
                r = http.get(FILE.format(day))
                if r.status_code in MISSING:
                    continue
                r.raise_for_status()  # their site is down: the others wouldn't load either
                try:
                    rows = parse(r.text)
                    if len(rows) < FEWEST:
                        raise ValueError(f"only {len(rows)} rows")
                except (ValueError, KeyError, IndexError) as e:
                    bad.append(f"{day}: {e}")
                    break
                columns = zip(
                    ("symbol", "short", "average_volume", "split"),
                    zip(*rows, strict=True),
                    strict=True,
                )
                path = os.path.join(folder, f"{day}.parquet")
                pq.write_table(
                    pa.table({k: list(v) for k, v in columns}), path + ".tmp",
                    compression="zstd", row_group_size=2_000,
                )  # fmt: skip
                os.replace(path + ".tmp", path)
                loaded += 1
                break
            else:
                if known_from(d.isoformat()) <= today.isoformat():
                    late.append(d.isoformat())
    say(f"short interest: {loaded} new counts" + (f"; MISSING: {', '.join(late)}" if late else ""))
    if bad:
        raise ValueError(f"unreadable: {'; '.join(bad)}")
    return loaded
