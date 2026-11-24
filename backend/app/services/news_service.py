import re
from datetime import UTC, datetime

from app.core.contracts import contracts
from app.core.ib_connection import ib_connection, ib_request

# Dow Jones headlines arrive prefixed with IB metadata, e.g. "{A:800015:L:en}".
_HEADLINE_META = re.compile(r"^\{[^}]*\}\s*")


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
    """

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
        ib = ib_connection.get_ib()
        con_id = (await contracts.stock(symbol)).conId
        if not provider_codes:
            providers = await ib_request(ib.reqNewsProvidersAsync(), "news providers")
            provider_codes = "+".join(p.code for p in providers)
        if not provider_codes:
            return []

        headlines = await ib_request(
            ib.reqHistoricalNewsAsync(con_id, provider_codes, start, end, total_results),
            f"news headlines for {symbol}",
        )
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
