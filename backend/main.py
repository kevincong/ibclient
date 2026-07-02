from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.api import account, orders, positions, watchlist, market, news
from app.core.ib_connection import ib_connection


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Connect to IBKR
    print("Starting up - connecting to IBKR...")
    await ib_connection.connect()
    yield
    # Shutdown: Disconnect from IBKR
    print("Shutting down - disconnecting from IBKR...")
    await ib_connection.disconnect()


app = FastAPI(title="IBKR Trading API", version="1.0.0", lifespan=lifespan)

# Configure CORS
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
    return {"status": "healthy"}
