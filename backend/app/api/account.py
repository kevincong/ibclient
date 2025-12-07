from fastapi import APIRouter, HTTPException
from app.services.account_service import account_service

router = APIRouter(prefix="/account", tags=["account"])

@router.get("/profile")
async def get_account_profile():
    try:
        summary = await account_service.get_account_summary()
        return {"success": True, "data": summary}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/portfolio")
async def get_portfolio():
    try:
        portfolio = await account_service.get_portfolio()
        return {"success": True, "data": portfolio}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
