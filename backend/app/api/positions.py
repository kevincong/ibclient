from fastapi import APIRouter

from app.api.responses import ok
from app.models.order_models import Symbol
from app.services.position_service import position_service

router = APIRouter(prefix="/positions", tags=["positions"])


@router.get("/")
async def get_positions():
    return ok(await position_service.get_positions())


@router.post("/close/{symbol}")
async def close_position(symbol: Symbol):
    return ok(await position_service.close_position(symbol))


@router.post("/close-all")
async def close_all_positions():
    results = await position_service.close_all_positions()
    failed = [r["symbol"] for r in results if r.get("status") == "Error"]
    if failed:
        # Partial close: report it as a failure but keep the per-symbol
        # results so the caller can see what did close.
        return {
            "success": False,
            "data": results,
            "detail": f"Failed to close: {', '.join(failed)}",
        }
    return ok(results)
