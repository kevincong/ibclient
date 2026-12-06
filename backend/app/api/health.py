from fastapi import APIRouter

from app.core.ib_connection import ib_connection
from app.core.market_calendar import now_ny, session
from app.services import data_feed, position_service

router = APIRouter(tags=["health"])


@router.get("/")
async def root():
    return {"message": "IBKR Trading API", "status": "running"}


def _server_version() -> int | None:
    """The connected TWS's API server version; None if it can't be read (health never fails on it)."""
    ib = ib_connection.ib
    try:
        return ib.client.serverVersion() if ib is not None else None
    except AttributeError:
        return None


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
        "server_version": _server_version() if connected else None,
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
    }
