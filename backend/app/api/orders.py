from fastapi import APIRouter, HTTPException
from app.services.order_service import order_service
from app.models.order_models import (
    MarketOrderRequest,
    LimitOrderRequest,
    StopOrderRequest,
    TrailingStopOrderRequest,
    QuickOrderRequest
)

router = APIRouter(prefix="/orders", tags=["orders"])

@router.post("/market")
async def place_market_order(order_request: MarketOrderRequest):
    try:
        result = await order_service.place_market_order(
            order_request.symbol,
            order_request.action,
            order_request.quantity
        )
        return {"success": True, "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/limit")
async def place_limit_order(order_request: LimitOrderRequest):
    try:
        result = await order_service.place_limit_order(
            order_request.symbol,
            order_request.action,
            order_request.quantity,
            order_request.limit_price,
            outside_rth=order_request.outside_rth,
            tif=order_request.tif,
            exchange=order_request.exchange,
            wait_fill=order_request.wait_fill
        )
        return {"success": True, "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/stop")
async def place_stop_order(order_request: StopOrderRequest):
    try:
        result = await order_service.place_stop_order(
            order_request.symbol,
            order_request.action,
            order_request.quantity,
            order_request.stop_price
        )
        return {"success": True, "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/trailing-stop")
async def place_trailing_stop_order(order_request: TrailingStopOrderRequest):
    try:
        result = await order_service.place_trailing_stop_order(
            order_request.symbol,
            order_request.action,
            order_request.quantity,
            order_request.trailing_percent,
            order_request.stop_price
        )
        return {"success": True, "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/open")
async def get_open_orders():
    try:
        orders = await order_service.get_open_orders()
        return {"success": True, "data": orders}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/cancel/{order_id}")
async def cancel_order(order_id: int):
    try:
        result = await order_service.cancel_order(order_id)
        return {"success": True, "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/quick")
async def place_quick_order(order_request: QuickOrderRequest):
    try:
        result = await order_service.place_quick_order(
            order_request.symbol,
            order_request.action
        )
        return {"success": True, "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
