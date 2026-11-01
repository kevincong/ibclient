import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import account, algos, market, news, orders, positions, watchlist
from app.core.contracts import contracts
from app.core.errors import AppError
from app.core.ib_connection import ib_connection
from app.core.market_calendar import NY, now_ny, session
from app.core.market_data import market_data
from app.services.market_service import market_service

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ibclient")


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Starting up - connecting to IBKR...")
    await ib_connection.start()
    yield
    log.info("Shutting down - disconnecting from IBKR...")
    await ib_connection.disconnect()


app = FastAPI(title="IBKR Trading API", version="1.0.0", lifespan=lifespan)


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    return JSONResponse(status_code=exc.status_code, content={"success": False, "detail": str(exc)})


def _error(status_code: int, detail, **extra) -> JSONResponse:
    return JSONResponse(
        status_code=status_code, content={"success": False, "detail": detail, **extra}
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    """422 in the standard envelope. ``detail`` stays a readable string (the
    frontend renders it directly); the structured list goes in ``errors``."""
    errors = jsonable_encoder(exc.errors())
    summary = "; ".join(
        f"{'.'.join(str(p) for p in e.get('loc', ())[1:]) or 'request'}: {e.get('msg')}"
        for e in errors
    )
    return _error(422, summary, errors=errors)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        headers=exc.headers,
        content={"success": False, "detail": exc.detail},
    )


@app.middleware("http")
async def unhandled_error_middleware(request: Request, call_next):
    """Anything that isn't an AppError (raw IB/library errors) gets the same
    envelope instead of a bare traceback response: a dropped IB socket is a
    503, an unanswered request a 504, everything else a 500."""
    try:
        return await call_next(request)
    except ConnectionError as e:
        log.warning("IB connection error on %s %s: %s", request.method, request.url.path, e)
        return _error(503, f"IBKR connection error: {e}")
    except TimeoutError:
        log.warning("Timeout on %s %s", request.method, request.url.path)
        return _error(504, "Timed out waiting for IBKR")
    except Exception as e:
        log.exception("Unhandled error on %s %s", request.method, request.url.path)
        return _error(500, str(e))


# Added after the error middleware so CORS is outermost and error responses
# still carry CORS headers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:3000",
    ],  # Vite default port and common React port
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(account.router)
app.include_router(orders.router)
app.include_router(positions.router)
app.include_router(watchlist.router)
app.include_router(market.router)
app.include_router(news.router)
app.include_router(algos.router)


@app.get("/")
async def root():
    return {"message": "IBKR Trading API", "status": "running"}


_last_data_probe = float("-inf")  # probe right away after a (re)start
DATA_PROBE_SECONDS = 15.0  # while the feed isn't ours
DATA_PROBE_LIVE_SECONDS = 60.0  # while it is
DATA_PROBE_SETTLE_SECONDS = 2.0  # wait for a competing-session error on a fresh request


async def _probe_market_data() -> None:
    """One reference quote: sets or clears the competing-session flag (e.g.
    the phone app taking or releasing the live feed)."""
    if not ib_connection.market_data_live:
        # A fresh request each time: a subscription IB rejected with 10197
        # isn't reliably resumed when the other session lets go.
        try:
            market_data.drop_idle(await contracts.stock("SPY"))
        except Exception as e:  # best effort; still probe below
            log.debug("market data probe: couldn't drop SPY subscription: %s", e)
    lost_before = not ib_connection.market_data_live
    signal_before = ib_connection.data_competing_at
    try:
        quote = await market_service.get_quote("SPY")
        # Historical data is the other channel a competing session blocks
        # (error 162/165 "different IP address"); 1-min bars aren't paced.
        await market_service.get_history("SPY", "1 min", "1800 S", False)
        if lost_before:
            # Let a competing-session error for this fresh request arrive.
            await asyncio.sleep(DATA_PROBE_SETTLE_SECONDS)
            if (
                not ib_connection.market_data_live
                and ib_connection.data_competing_at == signal_before
                and not (
                    quote.get("data_type") in ("delayed", "delayed-frozen")
                    and quote.get("bid") is not None
                    and quote.get("ask") is not None
                )
            ):
                # Fresh quote + history requests drew no 10197/162/165 and no
                # delayed data:
                # nobody else holds the feed. (Between sessions there's no
                # live tick to prove it positively.)
                ib_connection.note_live_data()
    except Exception as e:  # probe only; health must not fail
        log.debug("market data probe failed: %s", e)


@app.get("/health")
async def health():
    global _last_data_probe
    connected = ib_connection.connected
    server_ok = connected and ib_connection.server_connected
    data_live = ib_connection.market_data_live
    every = DATA_PROBE_LIVE_SECONDS if data_live else DATA_PROBE_SECONDS
    if connected and time.monotonic() - _last_data_probe > every:
        _last_data_probe = time.monotonic()
        asyncio.get_running_loop().create_task(_probe_market_data())
    lost_at = ib_connection.data_lost_since
    return {
        "status": "healthy" if server_ok else "degraded",
        "ib_connected": connected,
        # TWS itself can be up while its link to IB's servers is down (1100).
        "ib_server_connected": server_ok,
        "mode": ib_connection.mode,
        "accounts": ib_connection.ib.managedAccounts() if connected else [],
        # US equity session (RTH | EXT | OVERNIGHT | CLOSED) and the NY clock.
        "session": session(now := now_ny()),
        "ny_time": now.isoformat(timespec="seconds"),
        # False while another session (e.g. the IBKR mobile app on the same
        # username) holds the live market data; prices are delayed/frozen.
        "market_data": {
            "live": data_live,
            "competing_since": (
                datetime.fromtimestamp(lost_at, NY).isoformat(timespec="seconds")
                if lost_at and not data_live
                else None
            ),
            # What the other session is blocking: "quotes" (live prices are
            # delayed/frozen) and/or "historical" (bars and scanner refused).
            "blocked": sorted(ib_connection.data_lost_reasons) if not data_live else [],
        },
    }
