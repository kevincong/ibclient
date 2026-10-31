from fastapi import APIRouter, Query

from app.api.responses import ok
from app.models.order_models import Symbol
from app.services.news_service import news_service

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
