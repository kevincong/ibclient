from fastapi import APIRouter, HTTPException

from app.services.market_service import market_service

router = APIRouter(prefix="/market", tags=["market"])


@router.get("/price/{symbol}")
async def get_price(symbol: str):
    try:
        price = await market_service.get_price(symbol)
        return {"success": True, "data": {"symbol": symbol, "price": price}}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/quote/{symbol}")
async def get_quote(symbol: str):
    try:
        quote = await market_service.get_quote(symbol)
        return {"success": True, "data": quote}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/depth/{symbol}")
async def get_depth(symbol: str, num_rows: int = 5, smart_depth: bool = True):
    """Level 2 order book (top-of-book depth ladder) for microstructure algos."""
    try:
        book = await market_service.get_depth(symbol, num_rows, smart_depth)
        return {"success": True, "data": book}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/history/{symbol}")
async def get_history(symbol: str, bar_size: str = "5 mins",
                      duration: str = "2 D", use_rth: bool = False):
    try:
        bars = await market_service.get_history(symbol, bar_size, duration, use_rth)
        return {"success": True, "data": bars}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
