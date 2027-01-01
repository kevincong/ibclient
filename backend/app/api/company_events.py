from fastapi import APIRouter, Query

from app.api.responses import ok
from app.models.common import Symbol
from app.services.company.earnings_service import earnings_service
from app.services.company.short_interest_service import short_interest_service

router = APIRouter(tags=["fundamentals"])


# Plain functions: FastAPI runs them in a thread, so reading a file never holds up the orders.
@router.get("/short-interest/{symbol}")
def get_short_interest(
    symbol: Symbol, as_of: str | None = None, periods: int = Query(6, ge=1, le=48)
):
    """Shares sold short at the last counts known on ``as_of`` (YYYY-MM-DD, default today)."""
    return ok(short_interest_service.get(symbol, as_of, periods))


@router.get("/earnings/")
def get_earnings_calendar(days: int = Query(7, ge=0, le=90), as_of: str | None = None):
    """Who is expected to report in the next days, by day and part of the day."""
    return ok(earnings_service.calendar(days, as_of))


@router.get("/earnings/{symbol}")
def get_next_earnings(symbol: Symbol, as_of: str | None = None):
    """When a company is expected to report next."""
    return ok(earnings_service.next(symbol, as_of))
