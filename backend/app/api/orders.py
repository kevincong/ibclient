from fastapi import APIRouter

from app.api.responses import ok
from app.models.order_models import (
    BracketOrderRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    OnCloseOrderRequest,
    QuickOrderRequest,
    StopOrderRequest,
    TrailingStopOrderRequest,
)
from app.services.orders.order_service import order_service

router = APIRouter(prefix="/orders", tags=["orders"])


@router.post("/market")
async def place_market_order(req: MarketOrderRequest):
    return ok(await order_service.place_market_order(req.symbol, req.action, req.quantity))


@router.post("/limit")
async def place_limit_order(req: LimitOrderRequest):
    return ok(
        await order_service.place_limit_order(
            req.symbol,
            req.action,
            req.quantity,
            req.limit_price,
            outside_rth=req.outside_rth,
            tif=req.tif,
            exchange=req.exchange,
            wait_fill=req.wait_fill,
            oca_group=req.oca_group,
            oca_type=req.oca_type,
        )
    )


@router.post("/on-close")
async def place_on_close_order(req: OnCloseOrderRequest):
    return ok(
        await order_service.place_on_close_order(
            req.symbol,
            req.action,
            req.quantity,
            limit_price=req.limit_price,
            oca_group=req.oca_group,
            oca_type=req.oca_type,
        )
    )


@router.post("/stop")
async def place_stop_order(req: StopOrderRequest):
    return ok(
        await order_service.place_stop_order(
            req.symbol,
            req.action,
            req.quantity,
            req.stop_price,
            tif=req.tif,
            outside_rth=req.outside_rth,
            limit_price=req.limit_price,
        )
    )


@router.post("/trailing-stop")
async def place_trailing_stop_order(req: TrailingStopOrderRequest):
    return ok(
        await order_service.place_trailing_stop_order(
            req.symbol,
            req.action,
            req.quantity,
            req.trailing_percent,
            req.stop_price,
            tif=req.tif,
            outside_rth=req.outside_rth,
        )
    )


@router.post("/bracket")
async def place_bracket_order(req: BracketOrderRequest):
    return ok(
        await order_service.place_bracket_order(
            req.symbol,
            req.action,
            req.quantity,
            req.limit_price,
            req.stop_loss_price,
            take_profit_price=req.take_profit_price,
            tif=req.tif,
            exit_tif=req.exit_tif,
            outside_rth=req.outside_rth,
            wait_fill=req.wait_fill,
            oca_type=req.oca_type,
            stop_adjust_trigger_price=req.stop_adjust_trigger_price,
            stop_adjust_stop_price=req.stop_adjust_stop_price,
            stop_adjust_trailing_amount=req.stop_adjust_trailing_amount,
        )
    )


@router.post("/quick")
async def place_quick_order(req: QuickOrderRequest):
    return ok(await order_service.place_quick_order(req.symbol, req.action))


@router.get("/open")
async def get_open_orders():
    return ok(await order_service.get_open_orders())


@router.get("/executions")
async def get_executions():
    """Today's fills with commission and realized P&L."""
    return ok(await order_service.get_executions())


@router.post("/cancel-all")
async def cancel_all_orders():
    """Kill switch: global cancel of every open order in the account."""
    return ok(await order_service.cancel_all_orders())


@router.post("/cancel/{order_id}")
async def cancel_order(order_id: int):
    return ok(await order_service.cancel_order(order_id))


# Declared last so it never shadows the fixed GET paths above.
@router.get("/{order_id}")
async def get_order(order_id: int):
    """Status / fill progress / rejection messages of one order."""
    return ok(await order_service.get_order(order_id))
