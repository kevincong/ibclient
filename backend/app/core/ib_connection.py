import asyncio
import logging
from typing import Awaitable, Optional, TypeVar

from ib_async import IB

from app.core.config import get_connection_settings
from app.core.errors import NotConnectedError, UpstreamTimeoutError

log = logging.getLogger(__name__)

RECONNECT_DELAY_MIN = 2.0
RECONNECT_DELAY_MAX = 60.0

# ib_async's *Async requests have no timeout of their own: if TWS never
# answers (pacing, a wedged farm, a missing permission it doesn't error on)
# the HTTP request would hang forever. Every request goes through ib_request.
REQUEST_TIMEOUT = 15.0

# TWS <-> IB server connectivity (the socket to TWS stays up through these).
ERR_SERVER_LOST = 1100
ERR_SERVER_RESTORED_DATA_LOST = 1101   # market-data subscriptions are gone
ERR_SERVER_RESTORED = 1102

T = TypeVar("T")


async def ib_request(awaitable: Awaitable[T], what: str,
                     timeout: float = REQUEST_TIMEOUT) -> T:
    """Await an IB request with a ceiling; a timeout becomes a 504."""
    try:
        return await asyncio.wait_for(awaitable, timeout)
    except asyncio.TimeoutError as e:
        raise UpstreamTimeoutError(f"IBKR did not answer {what} within {timeout:g}s") from e


class IBConnection:
    """The process's single IB session, reconnected automatically.

    If TWS/Gateway is down at startup or drops later (restart, nightly
    reset), a background task retries with exponential backoff, so the
    backend recovers without a manual restart.

    ``epoch`` increments whenever streaming subscriptions are invalidated (a
    new session, or TWS reporting "connectivity restored - data lost"), so
    subscription caches know to start over.
    """

    def __init__(self):
        self.ib: Optional[IB] = None
        self.mode: Optional[str] = None
        self.server_connected = False
        self.epoch = 0
        self._reconnect_task: Optional[asyncio.Task] = None
        self._closing = False

    @property
    def connected(self) -> bool:
        return bool(self.ib and self.ib.isConnected())

    async def connect(self):
        if self.connected:
            return self.ib

        settings = get_connection_settings()
        self.mode = settings['mode']
        ib = IB()
        try:
            await ib.connectAsync(
                host=settings['host'],
                port=settings['port'],
                clientId=settings['client_id'],
                timeout=10
            )
        except Exception as e:
            log.warning("Failed to connect to TWS/Gateway (%s): %s", settings['mode'], e)
            ib.disconnect()
            return None

        # Use delayed-frozen data so price requests still return a value
        # without a live market-data subscription and outside RTH.
        ib.reqMarketDataType(4)
        ib.disconnectedEvent += self._on_disconnected
        ib.errorEvent += self._on_error
        self.ib = ib
        self.server_connected = True
        self.epoch += 1
        log.info("Connected to IBKR (%s, clientId %s)", self.mode, settings['client_id'])
        return ib

    async def start(self):
        """Connect at startup; if that fails, keep retrying in the background."""
        self._closing = False
        if not await self.connect():
            log.warning("Trading features unavailable until connected; retrying in background")
            self._schedule_reconnect()

    def _on_disconnected(self):
        self.server_connected = False
        if self._closing:
            return
        log.warning("Lost IBKR connection; reconnecting in background")
        self._schedule_reconnect()

    def _on_error(self, reqId, errorCode, errorString, contract):
        if errorCode == ERR_SERVER_LOST:
            self.server_connected = False
            log.warning("TWS lost connectivity to IB servers: %s", errorString)
        elif errorCode in (ERR_SERVER_RESTORED, ERR_SERVER_RESTORED_DATA_LOST):
            self.server_connected = True
            if errorCode == ERR_SERVER_RESTORED_DATA_LOST:
                self.epoch += 1
            log.info("TWS connectivity to IB servers restored (%s)", errorCode)

    def _schedule_reconnect(self):
        if self._reconnect_task and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.get_running_loop().create_task(self._reconnect_loop())

    async def _reconnect_loop(self):
        delay = RECONNECT_DELAY_MIN
        while not self._closing and not self.connected:
            await asyncio.sleep(delay)
            if await self.connect():
                return
            delay = min(delay * 2, RECONNECT_DELAY_MAX)

    async def disconnect(self):
        self._closing = True
        if self._reconnect_task:
            self._reconnect_task.cancel()
        if self.connected:
            self.ib.disconnect()
        self.ib = None
        self.server_connected = False

    def get_ib(self) -> IB:
        if not self.connected:
            raise NotConnectedError("Not connected to IBKR (TWS/Gateway down or reconnecting)")
        return self.ib


ib_connection = IBConnection()
