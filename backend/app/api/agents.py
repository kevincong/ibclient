import asyncio
from datetime import date

from fastapi import APIRouter

from app.api.responses import ok
from app.services.algos import agent_service

router = APIRouter(prefix="/agents", tags=["agents"])


@router.get("/decisions")
async def agent_decisions(day: date | None = None):
    """What the trading agents read on a day (default: the last one), what they decided and why, what
    it cost, and how the forecasts that ended turned out. From their own records; no IB request."""
    return ok(await asyncio.to_thread(agent_service.decisions, str(day) if day else None))
