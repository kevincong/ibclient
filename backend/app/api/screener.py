from typing import Any, List, Optional, Union
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.services.screener_service import screener_service
from app.services.watchlist_service import watchlist_service

router = APIRouter(prefix="/screener", tags=["screener"])


class Criterion(BaseModel):
    indicator: str
    operator: str  # "<", "<=", ">", ">=", "=="
    value: Union[float, bool, str, List[str]]


class ScanRequest(BaseModel):
    symbols: Optional[List[str]] = None
    watchlist: Optional[str] = None
    interval: str = "1d"
    criteria: List[Criterion] = []


@router.get("/presets")
async def get_presets():
    """Return predefined screener criteria presets."""
    return {"presets": screener_service.get_presets()}


@router.get("/indicators/{symbol}")
async def get_indicators(symbol: str, interval: str = "1d"):
    """Fetch all technical indicators for a single symbol."""
    try:
        result = await screener_service.get_indicators(symbol.upper(), interval)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/scan")
async def scan_stocks(request: ScanRequest):
    """
    Scan a list of symbols (or a watchlist) against technical indicator criteria.

    - If no criteria are provided, returns indicators for all symbols.
    - Criteria are ANDed together (all must be satisfied).
    """
    symbols = [s.upper() for s in (request.symbols or [])]
    if request.watchlist:
        wl = watchlist_service.get_watchlist(request.watchlist)
        existing = set(symbols)
        symbols += [s for s in wl if s not in existing]

    if not symbols:
        raise HTTPException(status_code=400, detail="Provide at least one symbol or a valid watchlist name")

    criteria = [c.model_dump() for c in request.criteria]
    result = await screener_service.scan(symbols, criteria, request.interval)
    return result
