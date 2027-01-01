import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import (
    account,
    agents,
    algos,
    allocator,
    backtests,
    company_events,
    fundamentals,
    futures,
    health,
    market,
    news,
    options,
    orders,
    positions,
    watchlist,
)
from app.core import request_guard
from app.core.errors import AppError
from app.core.ib import conn_events
from app.core.ib.ib_connection import ib_connection
from app.core.idempotency import IdempotentPosts
from app.core.orders.order_tags import ORDER_REF, clean
from app.services.company.news_feed_service import news_feed_service
from app.services.company.news_service import news_service
from app.services.orders import day_loss_watch

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ibclient")


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Starting up - connecting to IBKR...")
    conn_events.enable()  # the backend's connection history (the MCP servers don't write it)
    await ib_connection.start()
    background = [
        asyncio.create_task(day_loss_watch.run()),
        asyncio.create_task(news_feed_service.run()),
        asyncio.create_task(news_feed_service.collect_ib(news_service.get_headlines)),
    ]
    yield
    for task in background:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # a task that died must not keep the IB session from closing
            log.exception("a background task had failed")
    log.info("Shutting down - disconnecting from IBKR...")
    await ib_connection.disconnect()


# FastAPI's native OpenTelemetry (request spans, metrics, log records) off: this backend exports
# none. FastAPI turns each on when it takes the global provider for a configured one, which another
# library (mcp also depends on opentelemetry) could set. With opentelemetry 1.46 it took the default
# logger provider for one (the default moved to opentelemetry.logs) and fastapi 0.165.1 then called
# 1.46's get_logger with positional arguments it refuses: every request failed (CI 2026-12-04).
# Turn these back on only together with an OpenTelemetry provider and exporter.
app = FastAPI(
    title="IBKR Trading API",
    version="1.0.0",
    lifespan=lifespan,
    telemetry={"tracing": False, "metrics": False, "logs": False},
)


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
async def order_ref_middleware(request: Request, call_next):
    """Tag orders placed by this request (X-Order-Ref) — see order_tags."""
    token = ORDER_REF.set(clean(request.headers.get("x-order-ref")))
    try:
        return await call_next(request)
    finally:
        ORDER_REF.reset(token)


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


# Outside the error middleware, so a resent POST gets the first one's answer, errors included;
# inside the request guard, so a refused request is never stored.
app.add_middleware(IdempotentPosts)


CORS_ORIGINS = [
    "http://localhost:5173",
    "http://localhost:3000",
]  # Vite default port and common React port
ALLOWED_HOSTS = request_guard.allowed_hosts()


@app.middleware("http")
async def refuse_foreign_requests(request: Request, call_next):
    """Only this machine's host names, and no state change sent by another site's page
    (app/core/request_guard.py)."""
    refused = request_guard.refusal(
        request.method,
        request.headers.get("host", ""),
        request.headers.get("origin"),
        CORS_ORIGINS,
        ALLOWED_HOSTS,
    )
    if refused:
        log.warning("Refused %s %s: %s", request.method, request.url.path, refused[1])
        return _error(*refused)
    return await call_next(request)


# Added after the error middleware so CORS is outermost and error responses
# still carry CORS headers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(account.router)
app.include_router(orders.router)
app.include_router(options.router)
app.include_router(futures.router)
app.include_router(positions.router)
app.include_router(watchlist.router)
app.include_router(market.router)
app.include_router(news.router)
app.include_router(fundamentals.router)
app.include_router(company_events.router)
app.include_router(algos.router)
app.include_router(allocator.router)
app.include_router(agents.router)
app.include_router(backtests.router)
