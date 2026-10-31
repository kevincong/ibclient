from fastapi import APIRouter, HTTPException
from app.services.position_service import position_service

router = APIRouter(prefix="/positions", tags=["positions"])

@router.get("/")
async def get_positions():
    try:
        positions = await position_service.get_positions()
        return {"success": True, "data": positions}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/close/{symbol}")
async def close_position(symbol: str):
    try:
        result = await position_service.close_position(symbol)
        return {"success": True, "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/close-all")
async def close_all_positions():
    try:
        results = await position_service.close_all_positions()
        failed = [r['symbol'] for r in results if r.get('status') == 'Error']
        if failed:
            # Partial close: report it as a failure but keep the per-symbol
            # results so the caller can see what did close.
            return {"success": False, "data": results,
                    "detail": f"Failed to close: {', '.join(failed)}"}
        return {"success": True, "data": results}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
