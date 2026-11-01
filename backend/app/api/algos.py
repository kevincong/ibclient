import asyncio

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


@router.post("/{key}/start")
async def start_algo(key: str):
    """Launch the algo as a detached process (400 if it's already running)."""
    return ok(await asyncio.to_thread(algo_service.start, key))


@router.post("/{key}/stop")
async def stop_algo(key: str, flatten: bool = False):
    """Stop the algo. Its positions keep their broker stops, and a later run
    adopts them. ``flatten=true`` makes the algo close its own positions
    first; that runs in the background (status "flattening")."""
    return ok(await asyncio.to_thread(algo_service.stop, key, flatten))
