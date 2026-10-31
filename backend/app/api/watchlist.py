from fastapi import APIRouter, Query

from app.api.responses import ok
from app.core.errors import NotFoundError
from app.services.watchlist_service import watchlist_service

router = APIRouter(prefix="/watchlist", tags=["watchlist"])


@router.get("/")
async def list_watchlists():
    """Get all available watchlist names."""
    return ok({"watchlists": watchlist_service.list_watchlist_names()})


@router.get("/most-active")
async def get_most_active(limit: int = Query(20, ge=1, le=50)):
    """IBKR's most-active US stocks via market scanner (up to ``limit``)."""
    symbols = await watchlist_service.get_most_active(limit=limit)
    return ok({"name": "most-active", "symbols": symbols})


@router.get("/top-trade-rate")
async def get_top_trade_rate(limit: int = Query(20, ge=1, le=50)):
    """IBKR's 'Top Trade Rate' US stocks via market scanner (up to ``limit``)."""
    symbols = await watchlist_service.get_top_trade_rate(limit=limit)
    return ok({"name": "top-trade-rate", "symbols": symbols})


@router.get("/{name}")
async def get_watchlist(name: str):
    """Symbols in a configured watchlist (e.g. 'rsi')."""
    symbols = watchlist_service.get_watchlist(name)
    if not symbols:
        raise NotFoundError(f"Watchlist '{name}' not found or empty")
    return ok({"name": name, "symbols": symbols})


@router.post("/reload")
async def reload_watchlists():
    """Reload watchlist configuration from config file."""
    watchlist_service.reload_config()
    return ok({"message": "Watchlists reloaded successfully"})
