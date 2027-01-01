from typing import Literal

from fastapi import APIRouter, Query

from app.api.responses import ok
from app.models.common import Symbol
from app.services.market.market_service import market_service

router = APIRouter(prefix="/market", tags=["market"])


@router.get("/price/{symbol}")
async def get_price(symbol: Symbol):
    price = await market_service.get_price(symbol)
    return ok({"symbol": symbol, "price": price})


@router.get("/quote/{symbol}")
async def get_quote(symbol: Symbol):
    return ok(await market_service.get_quote(symbol))


@router.get("/contract/{symbol}")
async def get_contract_info(symbol: Symbol):
    """Stock type (COMMON/ETF/...), industry/category and listing for a symbol."""
    return ok(await market_service.get_contract_info(symbol))


@router.get("/flow/{symbol}")
async def get_order_flow(
    symbol: Symbol,
    seconds: float = Query(60.0, gt=0, le=3600),
    anchor: Literal["now", "last"] = "now",
):
    """Buy- vs sell-initiated volume over the last ``seconds`` (Lee-Ready on
    IB historical ticks). Needs only Level 1 data, unlike /depth."""
    return ok(await market_service.get_order_flow(symbol, seconds, anchor))


@router.get("/ticks/{symbol}")
async def get_ticks(
    symbol: Symbol, since: int = Query(0, ge=0), limit: int = Query(20000, ge=1, le=50000)
):
    """Tick-by-tick quotes and trades after sequence ``since`` (the first call
    starts the stream; a stream nobody reads for 60 s is cancelled). IB allows
    2 symbols at once (5 tick-by-tick requests per account)."""
    return ok(await market_service.get_ticks(symbol, since, limit))


@router.get("/ssr/{symbol}")
async def get_ssr(symbol: Symbol):
    """SEC Rule 201 (short sale restriction) state today, or on the next trading day when the
    market is shut: ``restricted`` (null = unknown), whether it carried over from the last
    session or triggered today, the previous close and the trigger price (90% of it)."""
    return ok(await market_service.get_ssr(symbol))


@router.get("/rvol/{symbol}")
async def get_relative_volume(symbol: Symbol, use_rth: bool = True):
    """Today's volume so far vs the average up to the same time of day over
    the prior sessions of the last week (``use_rth=false``: extended hours too)."""
    return ok(await market_service.get_relative_volume(symbol, use_rth))


@router.get("/depth/active")
async def get_depth_active():
    """The Level 2 books the backend streams now (IBKR allows 3 at once) and who reads
    each one (the readers' X-Order-Ref, e.g. ``algo:top_trade_rate``; seconds since
    each one's last read). Reading this never requests anything from IB."""
    return ok(market_service.depth_streaming())


@router.get("/depth/{symbol}")
async def get_depth(
    symbol: Symbol,
    num_rows: int = Query(5, ge=1, le=20),
    smart_depth: bool = True,
    peek: bool = False,
):
    """Level 2 order book (top-of-book depth ladder) for microstructure algos.

    ``peek=true`` (the dashboard): only a book already streaming, 404 otherwise; it never
    subscribes and doesn't count as a read, so it can't take a depth line, and adds each
    level's exchange, the spread, the depth-weighted imbalance and the microprice."""
    if peek:
        return ok(await market_service.peek_depth(symbol, num_rows))
    return ok(await market_service.get_depth(symbol, num_rows, smart_depth))


@router.get("/history/{symbol}")
async def get_history(
    symbol: Symbol,
    bar_size: str = "5 mins",
    duration: str = "2 D",
    use_rth: bool | None = None,
    end: str | None = None,
    adjusted: bool = False,
    index: str | None = Query(None, pattern=r"^[A-Za-z]{2,10}$"),
    quotes: bool = False,
):
    """``use_rth`` left out: intraday bars include extended hours; daily and longer bars are the
    regular session's, so ``close`` is the 16:00 close (with extended hours it is the last
    after-hours trade, 20:00).
    ``end`` (ISO date / datetime, New York time) pages back through history.
    ``adjusted``: dividend- and split-adjusted bars (total return), ending now.
    ``index``: the symbol is an index on that exchange (e.g. ``index=CBOE`` for
    VIX, VIX3M, VIX9D, SPX): TRADES bars, volume 0.
    ``quotes``: bid/ask bars instead of trades: ``open`` / ``close`` are the
    bar's average bid / ask, ``low`` / ``high`` its lowest bid / highest ask."""
    if (
        use_rth is None
    ):  # "1 day", "1 week", "1 month"; intraday sizes are "secs" / "min(s)" / "hour(s)"
        use_rth = bar_size.strip().lower().endswith(("day", "week", "month"))
    return ok(
        await market_service.get_history(
            symbol, bar_size, duration, use_rth, end, adjusted, index=index, quotes=quotes
        )
    )
