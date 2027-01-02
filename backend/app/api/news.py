from datetime import datetime

from fastapi import APIRouter, Query

from app.api.responses import ok
from app.core.company.news_feed import feed
from app.core.orders.order_tags import ORDER_REF
from app.models.common import Symbol
from app.models.news import SecondLookRequest, ToneRequest
from app.services.company.news_analysis_service import news_analysis_service
from app.services.company.news_feed_service import news_feed_service
from app.services.company.news_service import news_service
from app.services.company.share_sales_service import share_sales_service

router = APIRouter(prefix="/news", tags=["news"])


@router.get("/providers")
async def get_providers():
    return ok(await news_service.get_providers())


@router.get("/headlines/{symbol}")
async def get_headlines(
    symbol: Symbol,
    provider_codes: str = "",
    total_results: int = Query(20, ge=1, le=300),
    start: str = "",
    end: str = "",
):
    return ok(
        await news_service.get_headlines(
            symbol,
            provider_codes=provider_codes,
            total_results=total_results,
            start=start,
            end=end,
        )
    )


@router.get("/article/{provider_code}/{article_id}")
async def get_article(provider_code: str, article_id: str):
    return ok(await news_service.get_article(provider_code, article_id))


@router.post("/tone")
async def tone(req: ToneRequest):
    return ok({"tones": await news_analysis_service.tones(req.headlines)})


@router.post("/second-look")
async def second_look(req: SecondLookRequest):
    buy, why = await news_analysis_service.second_look(
        ORDER_REF.get() or "unknown", **req.model_dump()
    )
    return ok({"buy": buy, "why": why})


@router.get("/decisions")
def get_decisions(limit: int = Query(500, ge=1, le=5000)):
    """What the news algo did about each results story: bought, skipped and why, too late; newest last."""
    return ok(news_feed_service.decisions(limit))


@router.get("/share-sales/{symbol}")
async def get_share_sales(symbol: Symbol, since: datetime):
    """The company's SEC filings after ``since`` by which it sells shares or registers them for sale."""
    return ok(await share_sales_service.get(symbol, since))


@router.get("/feed")
async def get_feed(
    since: int = Query(0, ge=0), symbols: str = "", limit: int = Query(200, ge=1, le=5000)
):
    """New news from every source in the order it arrived, after item ``since``. Asking for ``symbols``
    keeps their IB headlines collected for ten minutes."""
    wanted = {s.strip().upper() for s in symbols.split(",") if s.strip()}
    news_feed_service.watch(wanted)
    items, seq, dropped = feed.since(since, wanted, limit)
    return ok(
        {
            "items": items,
            "seq": seq,  # ask with ``since`` = this next time
            "dropped": dropped,
            "sec": news_feed_service.status(),
        }
    )
