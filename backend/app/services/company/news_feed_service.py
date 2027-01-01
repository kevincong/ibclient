"""Fills the news feed (``core/company/news_feed.py``) from every source.

- **IB** (Dow Jones, Briefing.com): every headline read this backend makes joins (the news algo's cost nothing
  more). A stock a reader of the feed asks about is watched: read here every ``IB_EVERY_S`` unless someone else just
  did, until nobody has asked for ``WATCH_S``. Only headlines stamped within the last ``LIVE`` count as new.
- **SEC** (8-K, 6-K, Schedule 13D about listed companies): polled here, every ``SEC_EVERY_S``. Needs
  ``SEC_USER_AGENT``; ``NEWS_FEED_SEC=0`` turns it off.

The last two recorded days are reloaded at startup. A source without a good read for ``DOWN_S`` shows in ``/health``
``news_feed.down`` (the Discord notifier alerts, ``scripts/preflight.py`` warns).

Headlines are scored by FinBERT here, once, where the model can be loaded; a filing's title says nothing to it.
"""

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from app.core import clock, paths
from app.core.company.news_feed import feed
from app.core.errors import ModelUnavailableError, NotFoundError
from app.core.market_calendar import now_ny
from app.services.company.news_analysis_service import news_analysis_service

log = logging.getLogger(__name__)

LIVE = timedelta(minutes=10)
SEC_EVERY_S = 30.0
SEC_FIRST = timedelta(hours=1)  # how far back the first look goes
SEC_OVERLAP = timedelta(minutes=10)  # a filing can be listed a while after its acceptance time
SCORE_BATCH = 32
RESCORE = 200  # of the reloaded items
IB_EVERY_S = 60.0  # a watched stock's headlines are this old at most (when nothing else read them)
WATCH_S = 600.0
MAX_WATCHED = 200
DOWN_S = 300.0  # a source without a good read this long is reported
GIVE_UP = 3  # failures in a row that end a round: TWS isn't answering, don't wait out every stock's timeout
SYMBOL = re.compile(r"[A-Z][A-Z0-9. ]{0,11}")


# written by algo/news_sentiment_algo.py, one line a story
DECISIONS = paths.ALGO_LOGS / "news_sentiment.decisions.jsonl"


class NewsFeedService:
    def decisions(self, limit: int) -> list[dict]:
        try:
            lines = DECISIONS.read_text().splitlines()
        except OSError:
            return []
        rows = []
        for line in lines[-limit:]:
            try:
                rows.append(json.loads(line))
            except ValueError:  # a line being written
                continue
        return rows

    def __init__(self) -> None:
        self.sec_on = False
        self.sec_ok: str | None = None  # New York time of the last good look
        self.sec_error: str | None = None
        self._since: datetime | None = None
        self._sec_looked: str | None = None  # the last good look, for each item's ``looked_before``
        self._scored = 0  # seq up to which items have been through FinBERT
        self._watched: dict[str, float] = {}  # symbol -> clock.monotonic() a reader last asked
        self._read: dict[str, float] = {}  # symbol -> clock.monotonic() of its last headline read
        self._good: dict[
            str, float
        ] = {}  # source -> clock.monotonic() of its last good read (or first wish)
        self.ib_ok: str | None = None
        self.ib_error: str | None = None

    def watch(self, symbols: set[str]) -> None:
        now = clock.monotonic()
        symbols = {s for s in symbols if SYMBOL.fullmatch(s)}
        if symbols and not self._watched:
            self._good["IB"] = now  # nothing was asked for until now
        for symbol in sorted(symbols):
            if symbol in self._watched or len(self._watched) < MAX_WATCHED:
                self._watched[symbol] = now

    def _result(self, source: str, error: str | None) -> None:
        if error is None:
            self._good[source] = clock.monotonic()
        if source == "IB":
            self.ib_error = error
            self.ib_ok = now_ny().isoformat() if error is None else self.ib_ok
        else:
            self.sec_error = error
            self.sec_ok = now_ny().isoformat() if error is None else self.sec_ok

    async def read_watched(self, read: Callable[..., Awaitable[list]]) -> None:
        """One round over the watched stocks whose headlines are due."""
        now = clock.monotonic()
        self._watched = {s: at for s, at in self._watched.items() if now - at < WATCH_S}
        due = [s for s in self._watched if now - self._read.get(s, float("-inf")) >= IB_EVERY_S]
        in_a_row = 0
        for symbol in due:
            try:
                await read(symbol, total_results=10)
                self._result("IB", None)
                in_a_row = 0
            except NotFoundError:
                self._watched.pop(symbol, None)  # no such stock: not a failing source
            except Exception as e:  # one stock's failure must not end the round
                self._result("IB", f"{type(e).__name__}: {e}"[:200])
                self._read[symbol] = clock.monotonic()  # not again until it is due
                in_a_row += 1
                if in_a_row >= GIVE_UP:
                    break

    async def collect_ib(self, read: Callable[..., Awaitable[list]]) -> None:
        """The backend's background task for the watched stocks."""
        if os.environ.get("NEWS_FEED", "1") == "0":
            return
        while True:
            await self.read_watched(read)
            await asyncio.sleep(2.0)

    def note_headlines(self, symbol: str, rows: list[dict]) -> None:
        """Rows of ``news_service.get_headlines``: the new ones join the feed."""
        before = self._read.get(symbol)
        self._read[symbol] = clock.monotonic()
        self._result("IB", None)
        now = now_ny()
        # it arrived at the source between these two looks (None: the first look, so not known)
        looked = None if before is None else now - timedelta(seconds=clock.monotonic() - before)
        for row in sorted(rows, key=lambda r: r["time"]):
            try:
                at = datetime.fromisoformat(row["time"])
            except ValueError:
                continue
            if at.tzinfo and now - at <= LIVE:
                feed.add(
                    symbol,
                    row["providerCode"],
                    row["articleId"],
                    row["headline"],
                    at,
                    looked_before=looked and looked.isoformat(),
                )

    async def poll_sec(self, edgar) -> int:
        """One look at the SEC's latest filings; how many were new."""
        first = self._since is None
        since = self._since or now_ny() - SEC_FIRST
        added = 0
        for filing in await edgar.filings(since):
            e = filing.event
            # backlog: it was there before we looked, so its arrival time says nothing
            if feed.add(
                e.symbol,
                e.source,
                e.id,
                e.title,
                e.time,
                backlog=first,
                looked_before=self._sec_looked,
            ):
                added += 1
        self._sec_looked = now_ny().isoformat()
        self._since = max(since, now_ny() - SEC_OVERLAP)
        return added

    async def score(self) -> None:
        todo = [
            i
            for i in feed.after(self._scored)
            if i["tone"] is None and not i["source"].startswith("SEC")
        ]
        newest = feed.seq
        for at in range(0, len(todo), SCORE_BATCH):
            batch = todo[at : at + SCORE_BATCH]
            tones = await news_analysis_service.tones([i["title"] for i in batch])
            for item, tone in zip(batch, tones, strict=True):
                feed.scored(item, tone)
        self._scored = newest

    async def run(self) -> None:
        """The backend's background task."""
        if os.environ.get("NEWS_FEED", "1") == "0":
            return
        contact = os.environ.get("SEC_USER_AGENT", "").strip()
        edgar = None
        if contact and os.environ.get("NEWS_FEED_SEC", "1") != "0":
            from agents.sec import Edgar

            edgar = Edgar(contact)
        self.sec_on = edgar is not None
        self._good["SEC"] = clock.monotonic()
        try:
            feed.restore()
        except OSError as e:
            log.warning("news feed: earlier items not reloaded (%s)", e)
        self._scored = max(0, feed.seq - RESCORE)
        polled = float("-inf")
        try:
            while True:
                loop = asyncio.get_running_loop().time()
                if edgar and loop - polled >= SEC_EVERY_S:
                    polled = loop
                    try:
                        await self.poll_sec(edgar)
                        self._result("SEC", None)
                    except Exception as e:  # it must outlive anything a read can do
                        if self.sec_error is None:
                            log.warning(
                                "news feed: the SEC can't be read (%s: %s)", type(e).__name__, e
                            )
                        self._result("SEC", f"{type(e).__name__}: {e}"[:200])
                try:
                    await self.score()
                except ModelUnavailableError:
                    pass  # said once by the model's loader; items keep tone None
                except Exception as e:
                    log.warning("news feed: not scored (%s: %s)", type(e).__name__, e)
                await asyncio.sleep(2.0)
        finally:
            if edgar:
                await edgar.aclose()

    def status(self) -> dict:
        return {"on": self.sec_on, "last_ok": self.sec_ok, "error": self.sec_error}

    def health(self) -> dict:
        now = clock.monotonic()
        wanted = (["SEC"] if self.sec_on else []) + (["IB"] if self._watched else [])
        return {
            "sec": self.status(),
            "ib": {"watched": len(self._watched), "last_ok": self.ib_ok, "error": self.ib_error},
            # by the age of the last good read: a task that hangs or died is reported too
            "down": {
                s: round(now - self._good[s])
                for s in wanted
                if now - self._good.get(s, now) >= DOWN_S
            },
        }


news_feed_service = NewsFeedService()
