from fastapi import APIRouter, Query

from app.api.responses import ok
from app.services.algo_service import algo_service

router = APIRouter(prefix="/algos", tags=["algos"])


@router.get("/")
async def list_algos():
    """Every known algo with whether it's running and a summary of its latest run."""
    return ok(algo_service.list_algos())


@router.get("/{key}/log")
async def algo_log(key: str, lines: int = Query(200, ge=1, le=2000)):
    """The last ``lines`` lines of an algo's latest run log, classified by event kind."""
    return ok(algo_service.tail(key, lines))
