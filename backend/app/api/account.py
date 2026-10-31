from fastapi import APIRouter

from app.api.responses import ok
from app.services.account_service import account_service

router = APIRouter(prefix="/account", tags=["account"])


@router.get("/profile")
async def get_account_profile():
    return ok(await account_service.get_account_summary())


@router.get("/pnl")
async def get_pnl():
    """Daily / unrealized / realized P&L per account (streams after first call)."""
    return ok(await account_service.get_pnl())


@router.get("/portfolio")
async def get_portfolio():
    return ok(await account_service.get_portfolio())
