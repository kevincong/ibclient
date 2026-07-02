from ib_async import Stock

from app.core.ib_connection import ib_connection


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
        providers = await ib.reqNewsProvidersAsync()
        return [{"code": p.code, "name": p.name} for p in providers]

    async def _con_id(self, symbol: str) -> int:
        ib = ib_connection.get_ib()
        contract = Stock(symbol, "SMART", "USD")
        await ib.qualifyContractsAsync(contract)
        return contract.conId

    async def get_headlines(self, symbol: str, provider_codes: str = "",
                            total_results: int = 20, start: str = "",
                            end: str = "") -> list[dict]:
        """Historical headlines for a symbol, newest first.

        ``provider_codes`` is IBKR's '+'-joined provider string (e.g.
        ``"BRFG+DJNL"``); empty means "every subscribed provider". Empty
        start/end let IBKR pick its default lookback window.
        """
        ib = ib_connection.get_ib()
        con_id = await self._con_id(symbol)
        if not provider_codes:
            providers = await ib.reqNewsProvidersAsync()
            provider_codes = "+".join(p.code for p in providers)
        if not provider_codes:
            return []

        headlines = await ib.reqHistoricalNewsAsync(
            con_id, provider_codes, start, end, total_results
        )
        items = [
            {
                "time": str(h.time),
                "providerCode": h.providerCode,
                "articleId": h.articleId,
                "headline": h.headline,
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
        article = await ib.reqNewsArticleAsync(provider_code, article_id)
        return {
            "articleType": article.articleType,
            "articleText": article.articleText,
        }


news_service = NewsService()