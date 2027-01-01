from typing import Literal

from fastapi import APIRouter, Query

from app.api.responses import ok
from app.core.errors import BadRequestError
from app.models.common import Symbol
from app.models.option_models import (
    Expiry,
    OptionCloseRequest,
    OptionLegsOrderRequest,
    OptionLegsPreviewRequest,
    OptionStrategyOrderRequest,
    OptionStrategyPreviewRequest,
)
from app.services.market.option_service import option_service

router = APIRouter(prefix="/options", tags=["options"])


def _legs(req) -> list[dict]:
    return [leg.model_dump() for leg in req.legs]


@router.get("/strategies")
async def get_strategies():
    """Strategy catalog (legs by target delta) and the trend × volatility playbook."""
    return ok(option_service.catalog())


@router.get("/positions")
async def get_option_positions():
    return ok(option_service.get_positions())


@router.post("/positions/close/{con_id}")
async def close_option_position(con_id: int, req: OptionCloseRequest | None = None):
    req = req or OptionCloseRequest()
    return ok(await option_service.close_position(con_id, req.price_mode, req.limit_price))


@router.get("/chain/{symbol}")
async def get_chain(symbol: Symbol, expiry: str | None = None):
    """Expirations and strikes of the symbol's listed options. ``expiry``
    (YYYYMMDD): ``strikes`` is that expiration's own grid instead of the union
    of every expiration's (a monthly often lists $5 strikes where weeklies list $1)."""
    return ok(await option_service.get_chain(symbol, expiry))


@router.get("/quotes/{symbol}")
async def get_quotes(
    symbol: Symbol,
    expiry: Expiry | None = None,
    right: Literal["C", "P", "both"] = "both",
    strikes: str | None = Query(None, description="Comma-separated strikes"),
    around: int = Query(6, ge=1, le=15, description="Strikes each side of spot"),
):
    """Bid/ask, IV and greeks for one expiry (default: ~30 DTE)."""
    try:
        parsed = [float(k) for k in strikes.split(",") if k.strip()] if strikes else None
    except ValueError as e:
        raise BadRequestError(f"strikes must be comma-separated numbers: {strikes!r}") from e
    return ok(await option_service.get_quotes(symbol, expiry, right, parsed, around))


@router.get("/regime/{symbol}")
async def get_regime(symbol: Symbol):
    """Trend (strong/moderate up/down, range), volatility (IV rank) and
    squeeze state of the underlying, with the strategy they call for."""
    return ok(await option_service.get_regime(symbol))


@router.get("/recommend/{symbol}")
async def recommend(
    symbol: Symbol, quantity: int = Query(1, ge=1, le=500), dte: int | None = Query(None, ge=1)
):
    """Regime analysis plus the recommended strategy, built from live quotes."""
    return ok(await option_service.recommend(symbol, quantity, dte))


@router.post("/strategy/preview")
async def preview_strategy(req: OptionStrategyPreviewRequest):
    return ok(
        await option_service.build_strategy(
            req.symbol,
            req.strategy,
            req.quantity,
            req.dte,
            req.expiry,
            req.back_expiry,
            max_risk=req.max_risk,
        )
    )


@router.post("/strategy")
async def place_strategy(req: OptionStrategyOrderRequest):
    """Build a catalog strategy (or ``auto``) from fresh quotes and send it
    as one combo limit order."""
    return ok(
        await option_service.place_strategy(
            req.symbol,
            req.strategy,
            req.quantity,
            req.dte,
            req.expiry,
            req.back_expiry,
            price_mode=req.price_mode,
            limit_price=req.limit_price,
            tif=req.tif,
            wait_fill=req.wait_fill,
            max_risk=req.max_risk,
            allow_undefined_risk=req.allow_undefined_risk,
        )
    )


@router.post("/order/preview")
async def preview_legs(req: OptionLegsPreviewRequest):
    priced, _ = await option_service.price_legs(req.symbol, _legs(req), req.quantity)
    return ok(priced)


@router.post("/order")
async def place_legs_order(req: OptionLegsOrderRequest):
    """Explicit legs (1-4) as one order: a single option, or a combo (BAG)
    whose signed limit is + debit / - credit per unit."""
    return ok(
        await option_service.place_legs_order(
            req.symbol,
            _legs(req),
            req.quantity,
            price_mode=req.price_mode,
            limit_price=req.limit_price,
            tif=req.tif,
            wait_fill=req.wait_fill,
            allow_undefined_risk=req.allow_undefined_risk,
        )
    )
