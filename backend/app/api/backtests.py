import asyncio
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.api.responses import ok
from app.services.algos.backtest_service import backtest_service

router = APIRouter(prefix="/backtests", tags=["backtests"])


@router.get("/")
async def list_backtests():
    """Result folders (newest first), the algos that can be backtested and
    what the bar data covers."""
    return ok(await asyncio.to_thread(backtest_service.overview))


@router.get("/bars/{symbol}")
async def backtest_bars(symbol: str, start: datetime, end: datetime):
    """The backtest data's 1-minute bars for a symbol (naive times = New York)."""
    return ok(await asyncio.to_thread(backtest_service.bars, symbol.upper(), start, end))


@router.get("/scorecard")
async def paper_scorecard(day: date | None = None):
    """Every algo's real paper trades after commissions, from the fills saved
    after each close (`python -m backtest scorecard`), against its expectation.
    ``day`` = a saved day (default the latest). Read only; no IB request.
    Declared before ``/{run_id}``, which would otherwise take the path."""
    return ok(await asyncio.to_thread(backtest_service.scorecard, str(day) if day else None))


@router.get("/calendar")
async def performance_calendar():
    """Each saved day's net result of the algos' closed paper trades, per algo too, and the
    holidays between: the same figures as ``/scorecard``'s. Today is added as it stands, from the
    IB session's fills and positions (``live``, saved nowhere). Read only."""
    live = await backtest_service.today()
    return ok(await asyncio.to_thread(backtest_service.calendar, live))


class BacktestRequest(BaseModel):
    algo: str
    kind: Literal["run", "sweep"] = "run"
    start: date | None = Field(None, description="First day (default: all data)")
    end: date | None = Field(None, description="Last day")
    hours: str | None = Field(None, pattern=r"^\d\d:\d\d-\d\d:\d\d$", description="09:25-16:05")
    overrides: list[str] = Field(default_factory=list, description="NAME=value (--set)")
    grid: list[str] = Field(default_factory=list, description="NAME=v1,v2,... (--grid, sweeps)")


@router.post("/run")
async def run_backtest(req: BacktestRequest):
    """Launch a backtest or a sweep as a detached process (400 if one is
    already running or it exits at once, e.g. no bars for the range)."""
    return ok(await asyncio.to_thread(backtest_service.start, **req.model_dump()))


@router.get("/{run_id}")
async def get_backtest(run_id: str):
    """Summary + round trips of a run, or the ranked combinations of a sweep."""
    return ok(await asyncio.to_thread(backtest_service.get_run, run_id))


@router.post("/{run_id}/stop")
async def stop_backtest(run_id: str):
    return ok(await asyncio.to_thread(backtest_service.stop, run_id))


@router.delete("/{run_id}")
async def delete_backtest(run_id: str):
    """Delete a finished backtest's result folder."""
    return ok(await asyncio.to_thread(backtest_service.delete, run_id))
