from fastapi import APIRouter, HTTPException
from app.services.watchlist_service import watchlist_service

router = APIRouter(prefix="/watchlist", tags=["watchlist"])


@router.get("/")
async def list_watchlists():
    """Get all available watchlist names."""
    names = watchlist_service.list_watchlist_names()
    return {"watchlists": names}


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
