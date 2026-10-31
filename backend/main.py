import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import account, orders, positions, watchlist, market, news
from app.core.errors import AppError
from app.core.ib_connection import ib_connection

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
    return JSONResponse(status_code=exc.status_code,
                        content={"success": False, "detail": str(exc)})


@app.middleware("http")
async def unhandled_error_middleware(request: Request, call_next):
    """Anything that isn't an AppError (raw IB/library errors) becomes a 500
    with the same envelope instead of a bare traceback response."""
    try:
        return await call_next(request)
    except Exception as e:
        log.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"success": False, "detail": str(e)})


# Added after the error middleware so CORS is outermost and error responses
# still carry CORS headers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000"],  # Vite default port and common React port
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


@app.get("/")
async def root():
    return {"message": "IBKR Trading API", "status": "running"}


@app.get("/health")
async def health():
    connected = ib_connection.connected
    return {
        "status": "healthy" if connected else "degraded",
        "ib_connected": connected,
        "mode": ib_connection.mode,
    }
