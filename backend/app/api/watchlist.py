from fastapi import APIRouter, HTTPException
from app.services.watchlist_service import watchlist_service

router = APIRouter(prefix="/watchlist", tags=["watchlist"])


@router.get("/")
async def list_watchlists():
    """Get all available watchlist names."""
    names = watchlist_service.list_watchlist_names()
    return {"watchlists": names}


@router.get("/most-active")
async def get_most_active(limit: int = 20):
    """
    Get IBKR's most-active US stocks via market scanner.

    Args:
        limit: Maximum number of symbols (default 20).
    """
    try:
        symbols = await watchlist_service.get_most_active(limit=limit)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Scanner request failed: {e}")
    return {"name": "most-active", "symbols": symbols}


@router.get("/top-trade-rate")
async def get_top_trade_rate(limit: int = 20):
    """
    Get IBKR's 'Top Trade Rate' US stocks via market scanner.

    Args:
        limit: Maximum number of symbols (default 20).
    """
    try:
        symbols = await watchlist_service.get_top_trade_rate(limit=limit)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Scanner request failed: {e}")
    return {"name": "top-trade-rate", "symbols": symbols}


@router.get("/_debug/scan-codes")
async def list_scan_codes(query: str | None = None):
    """Temporary: list IBKR scanner codes + display names. Filter by `query`."""
    try:
        codes = await watchlist_service.list_scan_codes(query=query)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Scanner parameters request failed: {e}")
    return {"count": len(codes), "codes": codes}


@router.get("/{name}")
async def get_watchlist(name: str):
    """
    Get symbols from a specific watchlist.

    Args:
        name: The name of the watchlist (e.g., 'rsi')
    """
    symbols = watchlist_service.get_watchlist(name)
    if not symbols:
        raise HTTPException(status_code=404, detail=f"Watchlist '{name}' not found or empty")
    return {"name": name, "symbols": symbols}


@router.post("/reload")
async def reload_watchlists():
    """Reload watchlist configuration from config file."""
    watchlist_service.reload_config()
    return {"message": "Watchlists reloaded successfully"}
