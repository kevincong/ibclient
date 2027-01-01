from fastapi import APIRouter

from app.core.ib.ib_connection import ib_connection
from app.core.market_calendar import now_ny, session
from app.core.orders import day_loss
from app.services.company.news_feed_service import news_feed_service
from app.services.market import data_feed
from app.services.orders import position_service
from app.services.orders.order_service import order_service

router = APIRouter(tags=["health"])


@router.get("/")
async def root():
    return {"message": "IBKR Trading API", "status": "running"}


@router.get("/health")
async def health():
    connected = ib_connection.connected
    server_ok = connected and ib_connection.server_connected
    data_feed.schedule_probe()
    return {
        "status": "healthy" if server_ok else "degraded",
        "ib_connected": connected,
        # TWS itself can be up while its link to IB's servers is down (1100).
        "ib_server_connected": server_ok,
        "mode": ib_connection.mode,
        "client_id": ib_connection.client_id,
        # TWS / IB Gateway's API server version (None while disconnected): includeEarly needs 228+.
        "server_version": ib_connection.server_version,
        "accounts": ib_connection.ib.managedAccounts() if connected else [],
        # US equity session (RTH | EXT | OVERNIGHT | CLOSED) and the NY clock.
        "session": session(now := now_ny()),
        "ny_time": now.isoformat(timespec="seconds"),
        "market_data": data_feed.market_data_status(),
        # Why TWS refused the last connection attempt, with what to do about it (None = connected).
        "connect_error": None if connected else ib_connection.connect_error,
        # ib_async's own counts on the current IB session (since its connect): how
        # requests ended, throttling, the streams IB holds, IB error / warning codes.
        "ib_runtime": ib_connection.runtime_status(),
        # Positions TWS holds without a portfolio row: /positions answers 503 until they arrive
        # (after TWS restarted itself on 12-04 they never did). None while disconnected.
        "portfolio": position_service.portfolio_status(),
        # How long TWS has left the open-order list unanswered: closing a position needs it.
        "open_orders": order_service.open_orders_status(),
        # The most the account may lose today, the day so far, and whether new positions are refused.
        "day_loss": day_loss.status(ib_connection.mode),
        # The news feed's sources, and those not read for a while (``down``: seconds).
        "news_feed": news_feed_service.health(),
    }
