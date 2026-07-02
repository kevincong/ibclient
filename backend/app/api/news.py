from fastapi import APIRouter, HTTPException

from app.services.news_service import news_service

router = APIRouter(prefix="/news", tags=["news"])


@router.get("/providers")
async def get_providers():
    try:
        providers = await news_service.get_providers()
        return {"success": True, "data": providers}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/headlines/{symbol}")
async def get_headlines(symbol: str, provider_codes: str = "",
                        total_results: int = 20, start: str = "", end: str = ""):
    try:
        headlines = await news_service.get_headlines(
            symbol, provider_codes=provider_codes,
            total_results=total_results, start=start, end=end,
        )
        return {"success": True, "data": headlines}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/article/{provider_code}/{article_id}")
async def get_article(provider_code: str, article_id: str):
    try:
        article = await news_service.get_article(provider_code, article_id)
        return {"success": True, "data": article}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
