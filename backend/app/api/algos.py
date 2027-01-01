import asyncio

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from app.api.responses import ok
from app.services.algos.algo_service import algo_service

router = APIRouter(prefix="/algos", tags=["algos"])


@router.get("/")
async def list_algos():
    """Every known algo with whether it's running and a summary of its latest run."""
    return ok(algo_service.list_algos())


@router.get("/{key}/log")
async def algo_log(key: str, lines: int = Query(200, ge=1, le=2000)):
    """The last ``lines`` lines of an algo's latest run log, classified by event kind."""
    return ok(algo_service.tail(key, lines))


class StartRequest(BaseModel):
    sessions: list[str] | None = Field(
        None, description="Sessions to trade (RTH/EXT/OVERNIGHT) for algos that support it"
    )


@router.post("/{key}/start")
async def start_algo(key: str, req: StartRequest | None = None):
    """Launch the algo as a detached process (400 if it's already running)."""
    sessions = req.sessions if req else None
    return ok(await asyncio.to_thread(algo_service.start, key, sessions))


@router.post("/{key}/stop")
async def stop_algo(key: str, flatten: bool = False):
    """Stop the algo. Its positions keep their broker stops, and a later run
    adopts them. ``flatten=true`` makes the algo close its own positions
    first; that runs in the background (status "flattening")."""
    return ok(await asyncio.to_thread(algo_service.stop, key, flatten))
