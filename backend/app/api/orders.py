from fastapi import APIRouter

from app.api.responses import ok
from app.models.order_models import (
    MarketOrderRequest,
    LimitOrderRequest,
    StopOrderRequest,
    TrailingStopOrderRequest,
    QuickOrderRequest
)
from app.services.order_service import order_service

router = APIRouter(prefix="/orders", tags=["orders"])


@router.post("/market")
async def place_market_order(req: MarketOrderRequest):
    return ok(await order_service.place_market_order(req.symbol, req.action, req.quantity))


@router.post("/limit")
async def place_limit_order(req: LimitOrderRequest):
    return ok(await order_service.place_limit_order(
        req.symbol, req.action, req.quantity, req.limit_price,
        outside_rth=req.outside_rth, tif=req.tif,
        exchange=req.exchange, wait_fill=req.wait_fill,
    ))


@router.post("/stop")
async def place_stop_order(req: StopOrderRequest):
    return ok(await order_service.place_stop_order(
        req.symbol, req.action, req.quantity, req.stop_price
    ))


@router.post("/trailing-stop")
async def place_trailing_stop_order(req: TrailingStopOrderRequest):
    return ok(await order_service.place_trailing_stop_order(
        req.symbol, req.action, req.quantity, req.trailing_percent, req.stop_price
    ))


@router.get("/open")
async def get_open_orders():
    return ok(await order_service.get_open_orders())


@router.post("/cancel/{order_id}")
async def cancel_order(order_id: int):
    return ok(await order_service.cancel_order(order_id))


@router.post("/quick")
async def place_quick_order(req: QuickOrderRequest):
    return ok(await order_service.place_quick_order(req.symbol, req.action))
