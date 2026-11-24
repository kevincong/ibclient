"""News headline archive: ``backtest/data/news/<SYMBOL>.jsonl``.

IB serves a symbol's historical headlines about six months back for Dow
Jones (DJ-N / DJ-RTA / DJ-RTE), on a rolling window, and Briefing.com
sparsely back to late 2023. What falls off the window is gone, so the
archive is kept by running ``python -m backtest fetch --news SYMS`` at least
every few months (weekly is cheap): each run pages back from now until it
reaches headlines the archive already has, and merges.

One JSON object per line, oldest first: ``time`` (UTC, ISO with offset, as
``/news/headlines`` returns it), ``providerCode``, ``articleId``,
``headline``. ``articleId`` is the key; a headline seen again keeps its
first copy.

How IB pages: ``/news/headlines?start=`` acts as an exclusive "before"
cursor (``end`` is ignored), at most 300 per call, times at minute
resolution in UTC. A page can end in the middle of a minute, so the next
cursor is the page's oldest minute + 1 and the overlap is deduplicated.
"""

import bisect
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx

from . import DATA_DIR

NEWS_DIR = os.path.join(DATA_DIR, "news")
PAGE = 300  # IB's maximum per request
MAX_PAGES = 200  # safety stop: ~60k headlines, far more than IB keeps per symbol


def parse_time(stamp: str) -> datetime:
    """A headline time as an aware UTC datetime; a time without an offset is
    UTC, which is what IB sends."""
    dt = datetime.fromisoformat(stamp.split(".")[0].strip())
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def cursor(dt: datetime) -> str:
    """The ``start`` value that returns the headlines before ``dt`` + 1 minute."""
    return (dt.astimezone(UTC) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:00.0")


def path(folder: str, symbol: str) -> str:
    return os.path.join(folder, f"{symbol.upper()}.jsonl")


def load(folder: str, symbol: str) -> list[dict]:
    """The archived headlines of ``symbol``, oldest first ([] if none)."""
    try:
        with open(path(folder, symbol)) as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


def _normal(item: dict) -> dict:
    return {
        "time": parse_time(item["time"]).isoformat(sep=" "),
        "providerCode": item.get("providerCode", ""),
        "articleId": item["articleId"],
        "headline": item.get("headline", ""),
    }


def save(folder: str, symbol: str, items: list[dict]) -> None:
    os.makedirs(folder, exist_ok=True)
    rows = sorted(items, key=lambda h: (parse_time(h["time"]), h["articleId"]))
    target = path(folder, symbol)
    tmp = target + ".tmp"
    with open(tmp, "w") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    os.replace(tmp, target)


def archive(
    get: Callable[..., tuple[list | None, str | None]],
    folder: str,
    symbol: str,
    providers: str = "",
    say=print,
) -> tuple[int, int]:
    """Page ``symbol``'s headlines back from now and merge them into the
    archive. Stops at an empty page, at a page with nothing new that already
    reaches the archive's newest headline, or when a page doesn't go further
    back. ``get(path, **params)`` returns ``(data, error)``. Returns (added,
    total). An error saves nothing: a run is only merged whole, because the
    next run stops where it meets the archive and would never fill a gap
    behind a partial one."""
    known = {h["articleId"]: h for h in load(folder, symbol)}
    newest_known = max((parse_time(h["time"]) for h in known.values()), default=None)
    fresh: dict[str, dict] = {}
    start, oldest_seen = "", None
    for _ in range(MAX_PAGES):
        params = {"total_results": PAGE, "start": start}
        if providers:
            params["provider_codes"] = providers
        page, error = get(f"/news/headlines/{symbol}", **params)
        if error:
            say(f"news {symbol}: {error}; nothing saved, run it again")
            return 0, len(known)
        if not page:
            break
        items = [_normal(h) for h in page]
        new = [h for h in items if h["articleId"] not in known and h["articleId"] not in fresh]
        fresh.update((h["articleId"], h) for h in new)
        oldest = min(parse_time(h["time"]) for h in items)
        if not new and newest_known is not None and oldest <= newest_known:
            break  # reached what the archive already has
        if oldest_seen is not None and oldest >= oldest_seen:
            break  # no progress (more than a page in one minute)
        oldest_seen = oldest
        start = cursor(oldest)
    if fresh:
        save(folder, symbol, [*known.values(), *fresh.values()])
    return len(fresh), len(known) + len(fresh)


def fetch_news(
    backend_url: str,
    folder: str,
    symbols: list[str],
    providers: str = "",
    say=print,
    transport: httpx.BaseTransport | None = None,
) -> None:
    """Archive the headlines of each symbol (see :func:`archive`)."""
    with httpx.Client(base_url=backend_url, timeout=90.0, transport=transport) as http:

        def get(url: str, **params):
            try:
                r = http.get(url, params=params)
                body = r.json()
            except (httpx.HTTPError, ValueError) as e:
                return None, str(e)
            if r.status_code >= 400 or not body.get("success"):
                return None, str(body.get("detail") or f"HTTP {r.status_code}")
            return body["data"], None

        for symbol in dict.fromkeys(s.upper() for s in symbols):
            added, total = archive(get, folder, symbol, providers, say)
            rows = load(folder, symbol)
            span = f"{rows[0]['time'][:10]}..{rows[-1]['time'][:10]}" if rows else "empty"
            say(f"news {symbol}: +{added}, {total} headlines {span}")


class SimNews:
    """The archive as the simulated backend's ``/news/headlines``: a headline
    is visible once ``delay`` seconds have passed since its stamp (stamps are
    whole minutes, and a story reaches the feed some time after it is
    stamped, so serving it at the stamp would be look-ahead). Newest first,
    like the real endpoint, with its ``provider_codes``, ``total_results``
    and ``start`` (exclusive "before") parameters."""

    def __init__(self, folder: str = NEWS_DIR, delay: float = 60.0) -> None:
        self.folder, self.delay = folder, delay
        self._cache: dict[str, tuple[list[float], list[dict]]] = {}

    def _rows(self, symbol: str) -> tuple[list[float], list[dict]]:
        if symbol not in self._cache:
            rows = load(self.folder, symbol)
            self._cache[symbol] = ([parse_time(h["time"]).timestamp() for h in rows], rows)
        return self._cache[symbol]

    def headlines(
        self, symbol: str, now: float, total: int = 20, providers: str = "", start: str = ""
    ) -> list[dict]:
        stamps, rows = self._rows(symbol.upper())
        cut = bisect.bisect_right(stamps, now - self.delay)
        if start:
            cut = min(cut, bisect.bisect_left(stamps, parse_time(start).timestamp()))
        wanted = set(providers.split("+")) if providers else None
        out: list[dict] = []
        for row in reversed(rows[:cut]):
            if wanted is None or row["providerCode"] in wanted:
                out.append(dict(row))
                if len(out) >= max(1, min(int(total), PAGE)):
                    break
        return out
