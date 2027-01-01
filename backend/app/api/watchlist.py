from typing import Annotated

from fastapi import APIRouter, Query

from app.api.responses import ok
from app.core.errors import BadRequestError, NotFoundError
from app.services.market.watchlist_service import watchlist_service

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


@router.get("/scan-codes")
async def get_scan_codes():
    """IB's stock scan codes (``code``, ``name``) for ``/watchlist/scan/{code}``."""
    return ok({"codes": await watchlist_service.scan_codes()})


@router.get("/scan/{scan_code}")
async def scan(
    scan_code: str,
    limit: int = Query(20, ge=1, le=50),
    location: str = "STK.US.MAJOR",
    price_above: float | None = Query(None, ge=0),
    avg_volume_above: int | None = Query(None, ge=0),
    market_cap_above_m: float | None = Query(None, ge=0, description="market cap, $ millions"),
    filter: Annotated[list[str] | None, Query(description="any IB filter as NAME=VALUE")] = None,
):
    """Any IB stock scanner, e.g. ``HIGH_OPEN_GAP`` or ``SCAN_stVolumeVsAvg5min_DESC``,
    ranked symbols (up to ``limit``). The common filters have their own
    parameters; ``filter`` passes any other IB filter tag (``changePercAbove=3``)."""
    filters: dict[str, str] = {}
    for item in filter or []:
        name, sep, value = item.partition("=")
        if not sep:
            raise BadRequestError(f"filter must be NAME=VALUE, got {item!r}")
        filters[name.strip()] = value.strip()
    for name, value in (
        ("priceAbove", price_above),
        ("avgVolumeAbove", avg_volume_above),
        ("marketCapAbove1e6", market_cap_above_m),
    ):
        if value is not None:
            filters[name] = f"{value:g}" if isinstance(value, float) else str(value)
    symbols = await watchlist_service.scan(scan_code, limit, location, filters)
    return ok({"name": scan_code, "location": location, "filters": filters, "symbols": symbols})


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
