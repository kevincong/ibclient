import asyncio
import logging
import re
from datetime import UTC, datetime

from app.core import clock
from app.core.errors import UpstreamTimeoutError
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection, ib_request
from app.services.company.news_feed_service import news_feed_service

# Dow Jones headlines arrive prefixed with IB metadata, e.g. "{A:800015:L:en}".
_HEADLINE_META = re.compile(r"^\{[^}]*\}\s*")

log = logging.getLogger(__name__)


PROVIDERS_TTL = 600.0  # the subscribed providers, asked again after this
# News never goes ahead of orders: IB's requests leave in one first-in first-out queue (45 a second), so headline
# requests are asked one at a time, spaced out, and not right after an order.
HEADLINE_GAP_S = 0.2  # at most 5 headline requests a second (148 stocks in 30 s)
ORDER_QUIET_S = 1.0


def _utc(t) -> str:
    """IB stamps headlines in UTC without saying so; return them with the
    offset (``2026-11-23 23:08:00+00:00``) so no client reads them as New
    York time."""
    if isinstance(t, datetime):
        return (t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)).isoformat(sep=" ")
    return str(t)


class NewsService:
    """IBKR news access: providers, historical headlines, and article bodies.

    IBKR headlines require news-feed subscriptions (Reuters, Dow Jones, Briefing,
    the free ``BRFG``/``BRFUPDN`` etc.). The heavy lifting — sentiment scoring —
    lives in the algos; this service only surfaces the raw feed so the backend
    keeps sole ownership of the IB session.

    A headline request TWS lost in an outage stays unanswered in TWS: every
    repeat of it times out, also from a new API session (2026-12-28, three
    hours), while one asking for another count is answered. So a request that
    timed out is asked for one more from then on, and the answer cut.
    """

    def __init__(self) -> None:
        # (conId, start, count) TWS didn't answer
        self._unanswered: set[tuple[int, str, int]] = set()
        # (the IB session, when asked, "BZ+DJ-N")
        self._codes: tuple[object, float, str] | None = None
        self._turns = asyncio.Lock()
        self._asked = float("-inf")  # clock.monotonic() of the last headline request

    async def _turn(self) -> None:
        """Waits until a headline request may leave: its turn, the gap, and no order just sent."""
        async with self._turns:
            while True:
                due = max(self._asked + HEADLINE_GAP_S, ib_connection.last_order + ORDER_QUIET_S)
                if (wait := due - clock.monotonic()) <= 0:
                    break
                await asyncio.sleep(wait)
            self._asked = clock.monotonic()

    async def _all_codes(self, ib) -> str:
        """Every subscribed provider, asked once in a while: an algo polling many stocks would
        otherwise double its requests to IB and run into the pacing limit, which also holds orders."""
        kept = self._codes
        if kept and kept[0] is ib and clock.monotonic() - kept[1] < PROVIDERS_TTL:
            return kept[2]
        providers = await ib_request(ib.reqNewsProvidersAsync(), "news providers")
        codes = "+".join(p.code for p in providers)
        if codes:  # none may be a moment's answer: asked again next time
            self._codes = (ib, clock.monotonic(), codes)
        return codes

    async def get_providers(self) -> list[dict]:
        """News providers the connected account is subscribed to."""
        ib = ib_connection.get_ib()
        providers = await ib_request(ib.reqNewsProvidersAsync(), "news providers")
        return [{"code": p.code, "name": p.name} for p in providers]

    async def get_headlines(
        self,
        symbol: str,
        provider_codes: str = "",
        total_results: int = 20,
        start: str = "",
        end: str = "",
    ) -> list[dict]:
        """Historical headlines for a symbol, newest first, ``time`` in UTC
        with its offset. ``start`` (``YYYY-MM-DD HH:MM:SS.0``, UTC) returns
        the headlines before it, which is how to page back; IB ignores ``end``.

        ``provider_codes`` is IBKR's '+'-joined provider string (e.g.
        ``"BRFG+DJNL"``); empty means "every subscribed provider". Empty
        start/end let IBKR pick its default lookback window.
        """
        await self._turn()
        ib = ib_connection.get_ib()
        con_id = (await contracts.stock(symbol)).conId
        provider_codes = provider_codes or await self._all_codes(ib)
        if not provider_codes:
            return []

        count = total_results
        while (con_id, start, count) in self._unanswered:
            count += 1
        try:
            headlines = await ib_request(
                ib.reqHistoricalNewsAsync(con_id, provider_codes, start, end, count),
                f"news headlines for {symbol}",
            )
        except UpstreamTimeoutError:
            self._unanswered.add((con_id, start, count))
            raise
        items = [
            {
                "time": _utc(h.time),
                "providerCode": h.providerCode,
                "articleId": h.articleId,
                "headline": _HEADLINE_META.sub("", h.headline or ""),
            }
            for h in (headlines or [])
        ]
        # IBKR returns oldest-first; hand back newest-first so clients can act on
        # the freshest catalyst without re-sorting.
        items.sort(key=lambda x: x["time"], reverse=True)
        items = items[:total_results]
        try:
            news_feed_service.note_headlines(symbol, items)
        except Exception:  # the feed must never fail the headline read
            log.warning("news feed: headlines of %s not taken", symbol, exc_info=True)
        return items

    async def get_article(self, provider_code: str, article_id: str) -> dict:
        """Full article body for a headline's (providerCode, articleId)."""
        ib = ib_connection.get_ib()
        article = await ib_request(
            ib.reqNewsArticleAsync(provider_code, article_id), "news article"
        )
        return {
            "articleType": article.articleType,
            "articleText": article.articleText,
        }


news_service = NewsService()
