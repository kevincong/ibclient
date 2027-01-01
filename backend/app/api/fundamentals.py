from fastapi import APIRouter, Query

from app.api.responses import ok
from app.models.common import Symbol
from app.services.company.fundamentals_service import fundamentals_service

router = APIRouter(prefix="/fundamentals", tags=["fundamentals"])


# Plain functions: FastAPI runs them in a thread, so reading the file never holds up the orders.
@router.get("/")
def get_status():
    """How fresh the table of company figures is, and how many companies it holds."""
    return ok(fundamentals_service.status())


@router.get("/{symbol}")
def get_fundamentals(
    symbol: Symbol, as_of: str | None = None, quarters: int = Query(4, ge=1, le=40)
):
    """The figures a company had reported before ``as_of`` (YYYY-MM-DD, default today) opened."""
    return ok(fundamentals_service.get(symbol, as_of, quarters))
