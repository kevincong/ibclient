from fastapi import APIRouter, Query

from app.api.responses import ok
from app.models.common import Symbol
from app.models.order_models import ClosePositionRequest
from app.services.orders.hedge_service import hedge_service
from app.services.orders.position_service import NOT_CLOSED, position_service

router = APIRouter(prefix="/positions", tags=["positions"])


@router.get("/")
async def get_positions():
    return ok(await position_service.get_positions())


@router.get("/hedge/{symbol}")
async def get_hedge(
    symbol: Symbol,
    quantity: float = Query(..., description="Shares held: + long, - short"),
    price: float | None = Query(None, gt=0, description="Current price (default last close)"),
):
    """How to protect a stock position: a 2 x ATR stop, and a beta hedge in
    VOO / IYW (index ETFs no algo trades) with its risk cut and cost."""
    return ok(await hedge_service.suggest(symbol, quantity, price))


@router.post("/close/{symbol}")
async def close_position(symbol: Symbol, req: ClosePositionRequest | None = None):
    return ok(await position_service.close_position(symbol, req.shares if req else None))


@router.post("/close-all")
async def close_all_positions():
    results = await position_service.close_all_positions()
    failed = [f"{r['symbol']} ({r['status']})" for r in results if r.get("status") in NOT_CLOSED]
    if failed:
        # Partial close: report it as a failure but keep the per-symbol
        # results so the caller can see what did close.
        return {
            "success": False,
            "data": results,
            "detail": f"Failed to close: {', '.join(failed)}",
        }
    return ok(results)
