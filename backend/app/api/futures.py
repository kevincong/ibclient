from fastapi import APIRouter, Query

from app.api.responses import ok
from app.services.market.futures_service import futures_service

router = APIRouter(prefix="/futures", tags=["futures"])


@router.get("/markets")
async def get_markets():
    """The futures markets the platform knows: sector, delivery, months held, roll rule."""
    return ok(futures_service.markets())


@router.get("/positions")
async def get_positions():
    return ok(futures_service.positions())


@router.get("/chain/{root}")
async def get_chain(root: str, expired: bool = False):
    """A market's live contracts from IB, with the roll day of each one it would hold;
    ``expired``: also those IB still lists after their expiry (for building history)."""
    return ok(await futures_service.chain(root, expired))


@router.get("/active/{root}")
async def get_active(root: str):
    """The contract to hold today, its roll day, and the next one."""
    return ok(await futures_service.active(root))


@router.get("/history/{con_id}")
async def get_history(
    con_id: int,
    bar_size: str = "1 day",
    duration: str = Query("1 Y", pattern=r"^\d+ [SDWMY]$"),
    use_rth: bool = False,
    end: str | None = None,
):
    return ok(await futures_service.history(con_id, bar_size, duration, use_rth, end))


@router.get("/quote/{con_id}")
async def get_quote(con_id: int):
    return ok(await futures_service.quote(con_id))
