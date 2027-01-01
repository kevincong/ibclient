import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable
from datetime import UTC, datetime

from ib_async import IB, OrderStatus, TradeLogEntry

from app.core import clock
from app.core.config import get_connection_settings
from app.core.errors import NotConnectedError, PaperOnlyError, UpstreamTimeoutError
from app.core.ib import conn_events
from app.core.market_calendar import NY
from app.core.orders.order_tags import ORDER_REF, paper_only

log = logging.getLogger(__name__)


def _not_an_execution_echo(record: logging.LogRecord) -> bool:
    """ib_async logs every execution IB sends at INFO, also each one IB re-sends to
    answer reqExecutions: every GET /orders/executions (the dashboard polls it every
    15 s) wrote all of the day's fills again, ~88% of backend.log on 12-02. Live fills
    keep their own "execDetails: <fill>" line, and corrections their warning."""
    return record.msg != "execDetails %s"


def _not_a_scanner_cancel(record: logging.LogRecord) -> bool:
    """ib_async logs IB's routine end-of-scan notice ("Error 162 ... API scanner
    subscription cancelled") at ERROR: ~200 lines an hour (12-03), none of them a problem."""
    msg = str(record.msg)
    return not (msg.startswith("Error 162,") and SCANNER_CANCELLED_TEXT in msg.lower())


# Installed on import, so both processes that import this module get them: the backend and
# every MCP server.
logging.getLogger("ib_async.wrapper").addFilter(_not_an_execution_echo)
logging.getLogger("ib_async.wrapper").addFilter(_not_a_scanner_cancel)

RECONNECT_DELAY_MIN = 2.0
RECONNECT_DELAY_MAX = 60.0
# The IB session's ib_async counts go to the connection history this often (and on a lost
# connection or a stop): a crash loses at most this much of them.
RUNTIME_SNAPSHOT_SECONDS = 3600.0

# ib_async's *Async requests have no timeout of their own: if TWS never
# answers (pacing, a wedged farm, a missing permission it doesn't error on)
# the HTTP request would hang forever. Every request goes through ib_request.
REQUEST_TIMEOUT = 15.0

# TWS's own link to IB's servers dropped or came back. Our socket to TWS stays up through these.
ERR_SERVER_LOST = 1100
ERR_SERVER_RESTORED_DATA_LOST = 1101  # back, but IB dropped every market-data subscription
ERR_SERVER_RESTORED = 1102  # back, subscriptions kept
# A request refused because the account's lines are all in use.
ERR_MAX_TICKERS = 101  # streaming quote lines (100 per account)
ERR_MAX_DEPTH = 309  # market-depth lines (3 per account)
ERR_CLIENT_ID_IN_USE = 326
# What the user has to do in TWS when a connection is refused, by IB error code.
CONNECT_HINTS = {
    10141: "accept the paper-trading disclaimer in TWS (shown after each paper login)",
    502: "TWS / IB Gateway is not running, or its API is off (Configure > API > Settings)",
    ERR_CLIENT_ID_IN_USE: "every client id of the pool is in use (IB_CLIENT_ID_POOL)",
}
# A refused socket carries no IB code. 2026-12-06 23:45: TWS kept running after its Sunday-night restart but didn't
# listen until someone logged in again; the alert then said only "ConnectionRefusedError".
REFUSED_HINT = (
    "TWS / IB Gateway isn't accepting API connections: not running, waiting for a login (e.g. after its "
    "daily or weekly restart), or its API is off (Configure > API > Settings)"
)
CONNECT_TIMEOUT = 10
# A connected TWS can stop answering while its socket stays open (2026-12-02
# 06:3x: TWS's log silent since 23:29 and new connections reset, yet an MCP
# server's older session reported connected with live data while its SPY quote
# came back empty), so `connected` alone said all was well. The feed probe asks TWS for its clock
# (answered by TWS itself, no data farm involved): this many unanswered asks in
# a row and the link counts as hung until one is answered.
HEARTBEAT_TIMEOUT = 5.0
UNRESPONSIVE_AFTER = 2
# "No market data during competing live session": the same IBKR username is
# logged in elsewhere (e.g. the IBKR mobile app) and holds the live market
# data. A paper login borrows the live login's data, so this hits it too.
# Data falls back to delayed/frozen until the other session lets go.
ERR_COMPETING_SESSION = 10197
# Historical-data requests report the same situation as error 162 with this
# text instead of 10197.
ERR_HISTORICAL_DATA = 162
ERR_HISTORICAL_QUERY_WARNING = 165  # same text, sent as a warning
COMPETING_SESSION_TEXT = "connected from a different ip address"
# IB also answers the end of every scanner snapshot with error 162 and this text (the
# backend's scans end that way: ~200 an hour from the Scan Recorder and top trade rate on
# 12-03). Routine: not logged as an error, and kept out of ib_runtime's error counts, where
# 162 would read as the competing-login code.
SCANNER_CANCELLED_TEXT = "api scanner subscription cancelled"


def is_scanner_cancel(code, text) -> bool:
    return code == ERR_HISTORICAL_DATA and SCANNER_CANCELLED_TEXT in str(text).lower()


# Reference symbol for the live-feed check. The account has a live subscription for it, so a
# delayed quote for it means another login holds the live feed (a competing session doesn't
# always send 10197). Other symbols can't be used as evidence: one without a live subscription
# is delayed anyway (the fallback reqMarketDataType(4) asks for), which says nothing about the feed.
DATA_REFERENCE_SYMBOL = "SPY"


async def ib_request[T](awaitable: Awaitable[T], what: str, timeout: float = REQUEST_TIMEOUT) -> T:
    """Await an IB request with a ceiling; a timeout becomes a 504."""
    try:
        return await asyncio.wait_for(awaitable, timeout)
    except TimeoutError as e:
        raise UpstreamTimeoutError(f"IBKR did not answer {what} within {timeout:g}s") from e


def _less_routine(errors: dict, code: str, n: int) -> dict:
    """``errors`` with ``n`` taken off ``code``'s count (the key dropped at 0): the routine
    end-of-scan 162s, which ib_async counts among the errors."""
    left = errors.get(code, 0) - n
    out = {k: v for k, v in errors.items() if k != code}
    if left > 0:
        out[code] = left
    return out


def account_mode(accounts: list[str]) -> str | None:
    """paper_trading when every account TWS is logged in to is a paper one (IBKR numbers them DU...),
    live_trading when any is not, None when TWS reported none."""
    if not accounts:
        return None
    return "paper_trading" if all(a.startswith("DU") for a in accounts) else "live_trading"


class IBConnection:
    """The process's single IB session, reconnected automatically.

    If TWS/Gateway is down at startup or drops later (restart, nightly
    reset), a background task retries with exponential backoff, so the
    backend recovers without a manual restart.

    ``epoch`` increments with each new session, so subscription caches know to
    start over.
    """

    def __init__(self):
        self.last_order = float("-inf")  # clock.monotonic() of the last new order
        self.ib: IB | None = None
        self.connected_at: float | None = None  # epoch s of the current IB session
        self.scanner_cancels = 0
        # paper_trading | live_trading, from the accounts TWS is logged in to (account_mode). Not
        # from the config section, which can be wrong: IB_PORT=7496 (the live port) with IB_MODE
        # unset used to report "paper_trading". None until connected.
        self.mode: str | None = None
        self.client_id: int | None = None
        self.server_connected = False
        self.epoch = 0
        self._reconnect_task: asyncio.Task | None = None
        self._closing = False
        self.data_competing_at: float | None = None  # latest competing signal (epoch s)
        self.data_lost_since: float | None = None  # start of the current outage
        self.data_lost_reasons: set[str] = set()  # "quotes" / "historical"
        # Called when the live feed comes back (e.g. drop stale subscriptions).
        self.data_restored_callbacks: list = []
        # Called on notice 1101 ("restored - data lost"): IB dropped every subscription,
        # so each stream pool cancels and forgets its own and asks again on the next read.
        self.subscriptions_lost_callbacks: list = []
        # Called with the contract of a quote request IB refused for want of a
        # market-data line (error 101): market_data takes fewer from then on.
        self.lines_full_callbacks: list = []
        # Called with the contract of a depth request IB refused for want of a depth line (error 309).
        self.depth_full_callbacks: list = []
        # Called with the stream when ib_async ends one on an error (market_data's pools).
        self.stream_ended_callbacks: list = []
        # Called on an unconfirmed competing-session hint (a 10197 that isn't
        # on the reference symbol's live request): data_feed probes to check.
        self.data_suspect_callbacks: list = []
        self.live_data_at: float | None = None  # last quote with live data
        # Why the last connection attempt failed ({code, message, hint, at}); None once connected.
        self.connect_error: dict | None = None
        self.heartbeat_misses = 0  # unanswered heartbeats in a row
        self.unresponsive_since: float | None = None  # TWS hung since (epoch s)
        self._first_miss_at: float | None = None  # first unanswered heartbeat in a row

    @property
    def connected(self) -> bool:
        return bool(self.ib and self.ib.isConnected())

    @property
    def server_version(self) -> int | None:
        """The connected TWS's API server version (``includeEarly`` needs
        ``routing.EARLY_SESSION_SERVER_VERSION``); None while disconnected or
        when it can't be read (a status report never fails on it)."""
        if not self.connected or self.ib is None:
            return None
        try:
            return self.ib.client.serverVersion()
        except AttributeError:
            return None

    async def connect(self):
        if self.connected:
            return self.ib

        settings = get_connection_settings()
        self.mode = None  # until this session's accounts say which
        base, pool = settings["client_id"], settings["client_id_pool"]
        ib = None
        errors: list[tuple[int | None, str]] = []
        for client_id in range(base, base + pool):
            ib, in_use = await self._try_connect(settings, client_id, errors)
            if ib is not None:
                break
            if not in_use:
                self._record_connect_error(errors)
                return None  # TWS down / unreachable: the reconnect loop retries
            log.info("clientId %s already in use; trying %s", client_id, client_id + 1)
        if ib is None:
            log.warning("All clientIds %s-%s are in use", base, base + pool - 1)
            self._record_connect_error(
                [(ERR_CLIENT_ID_IN_USE, f"client ids {base}-{base + pool - 1} in use")]
            )
            return None
        self.connect_error = None
        self.heartbeat_misses = 0
        self.unresponsive_since = None
        self._first_miss_at = None
        self.client_id = client_id

        # Market data type 4 = live where it can be, with fallbacks: IB still sends live quotes for
        # every symbol the account has a live subscription for, while that market trades. Only where
        # live isn't available does it fall back: frozen (the last live values) while the market is
        # shut, delayed for a symbol without a live subscription, delayed-frozen for both. Type 1
        # (live only) would answer those with errors or empty quotes. Each ticker reports the type
        # IB actually sent (``marketDataType``), which quotes pass on as ``data_type`` / ``live``.
        ib.reqMarketDataType(4)
        ib.disconnectedEvent += self._on_disconnected
        ib.errorEvent += self._on_error
        ib.streamErrorEvent += self._on_stream_error
        # Imported here, not at the top: stop_fills imports market_data, which imports this module.
        from app.core.orders import stop_fills

        ib.execDetailsEvent += stop_fills.on_exec  # where each live stop fill stood
        self.ib = ib
        self.mode = account_mode(ib.managedAccounts())
        if self.mode != settings["mode"]:
            log.warning(
                "config says %s, but TWS's %d account(s) say %s: reporting that",
                settings["mode"],
                len(ib.managedAccounts()),
                self.mode or "unknown",
            )
        self.connected_at = time.time()
        self.scanner_cancels = 0  # this session's routine 162s (ib_async counts them as errors)
        self.server_connected = True
        self.epoch += 1
        log.info("Connected to IBKR (%s, clientId %s)", self.mode, client_id)
        conn_events.record("connected", client_id=client_id)
        return ib

    def _record_connect_error(self, errors: list[tuple[int | None, str]]) -> None:
        """Keep the most telling reason: the last IB error code with a hint, else the last one."""
        if not errors:
            errors = [(None, "no answer from TWS / IB Gateway")]
        code, message = next(
            ((c, m) for c, m in reversed(errors) if c in CONNECT_HINTS), errors[-1]
        )
        self.connect_error = {
            "code": code,
            "message": message,
            "hint": CONNECT_HINTS.get(code)
            if code is not None
            else REFUSED_HINT
            if "ConnectionRefused" in message or "Connection refused" in message
            else None,
            "at": time.time(),
        }
        conn_events.record("connect_failed", code=code, message=message)

    @staticmethod
    async def _try_connect(
        settings: dict, client_id: int, errors: list | None = None
    ) -> tuple[IB | None, bool]:
        """(connected IB, False) on success; (None, True) when TWS says the
        client id is taken (error 326 — returned at once instead of waiting
        out the timeout); (None, False) on any other failure. IB errors seen
        while connecting, and the failure itself, are appended to ``errors``."""
        ib = IB()
        in_use = asyncio.Event()

        def on_error(_req_id, code, msg, _contract):
            if errors is not None:
                errors.append((code, msg))
            if code == ERR_CLIENT_ID_IN_USE:
                in_use.set()

        ib.errorEvent += on_error
        connecting = asyncio.ensure_future(
            ib.connectAsync(
                host=settings["host"],
                port=settings["port"],
                clientId=client_id,
                timeout=CONNECT_TIMEOUT,
            )
        )
        refused = asyncio.ensure_future(in_use.wait())
        try:
            await asyncio.wait({connecting, refused}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ib.errorEvent -= on_error
            refused.cancel()
        if in_use.is_set():
            connecting.cancel()
            with contextlib.suppress(BaseException):
                await connecting
            ib.disconnect()
            return None, True
        try:
            connecting.result()
        except Exception as e:
            log.warning("Failed to connect to TWS/Gateway (%s): %s", settings["mode"], e)
            if errors is not None:
                errors.append((None, f"{type(e).__name__}: {e}".rstrip(": ")))
            ib.disconnect()
            return None, False
        return ib, False

    def record_runtime(self, reason: str) -> None:
        """Save this IB session's ib_async counts (``runtime_status``) in the connection
        history: they die with the session, and a day's timeouts / refusals / throttling are
        otherwise lost (``backtest outages`` prints them)."""
        try:
            status = self.runtime_status()
        except Exception as e:  # never break connection handling for a report
            log.warning("ib_runtime not readable for the history: %s", e)
            return
        if status and status.get("since"):
            conn_events.record("runtime", reason=reason, **status)

    async def _runtime_snapshots(self):
        while not self._closing:
            await asyncio.sleep(RUNTIME_SNAPSHOT_SECONDS)
            if self.connected:
                self.record_runtime("hourly")

    async def start(self):
        """Connect at startup; if that fails, keep retrying in the background."""
        self._closing = False
        conn_events.record("start")
        self._snapshot_task = asyncio.get_running_loop().create_task(self._runtime_snapshots())
        if not await self.connect():
            log.warning("Trading features unavailable until connected; retrying in background")
            self._schedule_reconnect()

    def _on_disconnected(self):
        self.server_connected = False
        if self._closing:
            return
        log.warning("Lost IBKR connection; reconnecting in background")
        self.record_runtime("lost")  # the session's counts, before a reconnect starts new ones
        conn_events.record("lost")
        self._schedule_reconnect()

    # --- is the connected TWS answering? ---

    @property
    def responsive(self) -> bool:
        return self.unresponsive_since is None

    def note_heartbeat(self, answered: bool) -> None:
        if answered:
            if self.unresponsive_since is not None:
                log.info(
                    "TWS answers again after %.0f s without answers",
                    time.time() - self.unresponsive_since,
                )
                conn_events.record("responsive")
            self.heartbeat_misses = 0
            self.unresponsive_since = None
            self._first_miss_at = None
            return
        self.heartbeat_misses += 1
        if self._first_miss_at is None:
            self._first_miss_at = time.time()
        if self.heartbeat_misses >= UNRESPONSIVE_AFTER and self.unresponsive_since is None:
            self.unresponsive_since = time.time()
            # The outage report dates the hang from the first unanswered heartbeat, not from here.
            conn_events.record(
                "unresponsive", since=round(self._first_miss_at, 3), misses=self.heartbeat_misses
            )
            log.warning(
                "TWS is connected but not answering (%d heartbeats missed): its API looks hung;"
                " restart TWS if it doesn't recover",
                self.heartbeat_misses,
            )

    async def heartbeat(self) -> bool | None:
        """Ask TWS for its clock: True answered, False timed out (counted),
        None not asked (not connected) or failed otherwise (not counted)."""
        ib = self.ib
        if ib is None or not self.connected:
            return None
        try:
            await ib_request(ib.reqCurrentTimeAsync(), "current time", HEARTBEAT_TIMEOUT)
        except UpstreamTimeoutError:
            self.note_heartbeat(False)
            return False
        except Exception as e:  # a dropped socket is the disconnect handler's business
            log.debug("heartbeat failed: %s", e)
            return None
        self.note_heartbeat(True)
        return True

    # --- live market data state (competing sessions) ---

    @property
    def market_data_live(self) -> bool:
        """False from a competing-session signal (a 10197 on the reference symbol, a 162 / 165
        naming another IP address, or a delayed reference quote) until a quote from our own live
        feed arrives after it."""
        lost = self.data_competing_at
        return lost is None or (self.live_data_at is not None and self.live_data_at > lost)

    def note_live_data(self) -> None:
        """A quote arrived from our own feed (live, or frozen while closed)."""
        was_live = self.market_data_live
        self.live_data_at = time.time()
        if not was_live:
            log.info("Live market data restored")
            conn_events.record("data_restored")
            for callback in self.data_restored_callbacks:
                try:
                    callback()
                except Exception as e:  # never let a hook break a quote
                    log.warning("data-restored hook failed: %s", e)

    def note_quote(self, symbol: str, data_type: str, has_book: bool) -> None:
        """Feed-state evidence from a quote: a live/frozen book is our feed;
        a delayed reference quote means another session holds it."""
        if has_book and data_type in ("live", "frozen"):
            self.note_live_data()
        elif (
            symbol == DATA_REFERENCE_SYMBOL
            and has_book
            and data_type in ("delayed", "delayed-frozen")
        ):
            # Only delayed *prices* prove the live feed is held elsewhere:
            # between sessions IB may label an empty quote "delayed" (bid/ask
            # -1) even when nobody else is logged in.
            self._lose_data(f"{symbol} quote is {data_type}", "quotes")

    def _lose_data(self, why: str, kind: str) -> None:
        """``kind``: "quotes" (live quotes held elsewhere) or "historical"
        (historical data / scanner refused: another session is logged in)."""
        now = time.time()
        self.data_lost_reasons.add(kind)
        if self.market_data_live:
            log.warning(
                "Live market data lost: competing session (IBKR mobile/web logged in?): %s", why
            )
            self.data_lost_since = now  # first signal of this outage
            conn_events.record("data_lost", kind=kind, why=str(why)[:200])
            self.data_lost_reasons = {kind}
        self.data_competing_at = now  # latest signal

    def _suspect_data(self) -> None:
        if not self.market_data_live:
            return  # already lost; the lost-state probe handles recovery
        for callback in self.data_suspect_callbacks:
            try:
                callback()
            except Exception as e:  # never let a hook break error handling
                log.warning("data-suspect hook failed: %s", e)

    def _keep_rejection(self, req_id, code, text) -> None:
        """Keep a rejected order's reason in its log, which ``GET /orders/{id}`` and closes report.
        TWS sends the status Inactive, then ~1 ms later the error with the reason, and ib_async
        ignores an error on an order already ended (paper 2026-12-22: 201 "Invalid OCA handling
        method" left ``messages`` empty)."""
        wrapper = getattr(self.ib, "wrapper", None)
        trade = getattr(wrapper, "trades", {}).get((getattr(wrapper, "clientId", None), req_id))
        if trade is None or trade.orderStatus.status != OrderStatus.Inactive:
            return
        if not any(e.errorCode for e in trade.log):
            message = f"Error {code}, reqId {req_id}: {text}"
            trade.log.append(TradeLogEntry(datetime.now(UTC), OrderStatus.Inactive, message, code))

    def _on_error(self, _req_id, errorCode, errorString, contract):
        self._keep_rejection(_req_id, errorCode, errorString)
        if is_scanner_cancel(errorCode, errorString):
            self.scanner_cancels += 1
            return
        if errorCode == ERR_COMPETING_SESSION:
            if contract is not None and getattr(contract, "symbol", None) == DATA_REFERENCE_SYMBOL:
                # On the reference symbol's own live request: confirmed.
                self._lose_data(errorString, "quotes")
            else:
                # Only a hint. IB also sends 10197 for requests we cancelled
                # ~10 s earlier (seen on paper 2026-11-18: the request had
                # ended, contract None), so check with a fresh reference
                # quote before pausing anything.
                log.info("10197 on request %s (%s): checking the feed", _req_id, contract)
                self._suspect_data()
            return
        if errorCode in (ERR_HISTORICAL_DATA, ERR_HISTORICAL_QUERY_WARNING) and (
            COMPETING_SESSION_TEXT in str(errorString).lower()
        ):
            # The text names the cause itself ("connected from a different
            # IP address"): no confirmation needed.
            self._lose_data(errorString, "historical")
        if errorCode == ERR_MAX_TICKERS:
            for callback in self.lines_full_callbacks:
                callback(contract)
        if errorCode == ERR_MAX_DEPTH:
            for callback in self.depth_full_callbacks:
                callback(contract)
        if errorCode == ERR_SERVER_LOST:
            self.server_connected = False
            log.warning("TWS lost connectivity to IB servers: %s", errorString)
            conn_events.record("server_lost", code=errorCode)
        elif errorCode in (ERR_SERVER_RESTORED, ERR_SERVER_RESTORED_DATA_LOST):
            self.server_connected = True
            log.info("TWS connectivity to IB servers restored (%s)", errorCode)
            conn_events.record("server_restored", code=errorCode)
            if errorCode == ERR_SERVER_RESTORED_DATA_LOST:
                for callback in self.subscriptions_lost_callbacks:
                    try:
                        callback()
                    except Exception as e:  # never let a hook break the error handler
                        log.warning("subscriptions-lost hook failed: %s", e)

    def _on_stream_error(self, stream, _errorCode, _errorString, ended):
        if ended:
            for callback in self.stream_ended_callbacks:
                callback(stream)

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
        if self.connected:
            self.record_runtime("stop")
        conn_events.record("stop")
        if self._reconnect_task:
            self._reconnect_task.cancel()
        if getattr(self, "_snapshot_task", None):
            self._snapshot_task.cancel()
        if self.connected:
            self.ib.disconnect()
        self.ib = None
        self.server_connected = False

    def get_ib(self) -> IB:
        if not self.connected:
            raise NotConnectedError("Not connected to IBKR (TWS/Gateway down or reconnecting)")
        return self.ib

    def order_ib(self) -> IB:
        """``get_ib`` for placing a NEW order: refused while TWS has no link to
        IB's servers. The order couldn't reach the market, and an algo retrying
        it would queue copies in TWS that may all go out when the link returns
        (2026-11-24: 15 identical exits in 16 minutes). Cancels use ``get_ib``:
        an order already sent must stay cancellable. Closes call this before
        cancelling the stops they replace.

        Every new order passes here, so this is also where an agent's (``order_tags.paper_only``)
        is refused unless every account TWS is logged in to is a paper one."""
        ib = self.get_ib()
        ref = ORDER_REF.get()
        if paper_only(ref) and account_mode(ib.managedAccounts()) != "paper_trading":
            raise PaperOnlyError(
                f"{ref} trades paper accounts only, and TWS isn't on one: not sent"
            )
        if not self.server_connected:
            raise NotConnectedError(
                "TWS has no connection to IBKR's servers: new orders are refused until it is back"
            )
        self.last_order = clock.monotonic()  # what can wait (news) keeps off the line just after
        return ib

    def history_ib(self) -> IB:
        """``get_ib`` for a historical data request (bars, ticks): refused at once while TWS has
        no link to IB's servers. Such a request can only wait out its timeout (30 s), and its
        cancel draws error 366; raising (503) rather than answering [] keeps it from reading as
        "no bars"."""
        return self.server_ib("historical data is unavailable")

    def server_ib(self, refused: str) -> IB:
        """``get_ib`` for a request only IB's servers answer (history, contract details): a 503
        at once while TWS has no link to them, instead of waiting out the request's timeout.
        12-12: in 2.5 h without the servers, ~4,900 contract lookups (quote polls of symbols not
        yet cached) each waited their 15 s and were abandoned."""
        ib = self.get_ib()
        if not self.server_connected:
            raise NotConnectedError(
                f"TWS has no connection to IBKR's servers: {refused} until it is back"
            )
        return ib

    def runtime_status(self) -> dict | None:
        """What ib_async counted on the current IB session (``IB.runtimeState()``):
        how requests ended, throttling, the streams IB holds for us, and IB's error
        and warning codes. Counts start at ``since`` (each connection is a new
        session). None before the first connection."""
        ib = self.ib
        state = getattr(ib, "runtimeState", None)
        if state is None:
            return None
        st = state()
        c, s, r = st.counters, st.subscriptions, st.requests
        return {
            "since": (
                datetime.fromtimestamp(self.connected_at, NY).isoformat(timespec="seconds")
                if self.connected_at
                else None
            ),
            # Requests by how they ended. A timed-out request returned no data, which says nothing
            # about whether IB has any (e.g. bars: /market/history answers it with a 504, not []).
            "requests": {
                "opened": c.requestsOpened,
                "answered": c.requestsAnswered,
                "refused": c.requestsRefused,
                "failed": c.requestsFailed,
                "timed_out": c.requestsTimedOut,
                "abandoned": c.requestsAbandoned,
                "disconnected": c.requestsDisconnected,
                "waiting": r.waitingCallers,
            },
            # ib_async holds requests back to IB's pacing (maxRequests per interval).
            "throttling": st.transport.throttling,
            "throttle_starts": c.throttleStarts,
            "queued_most": c.mostQueued,
            # Streams IB holds for this session now (market data = quote lines).
            "streams": {
                "market_data": s.marketData,
                "depth": s.marketDepth,
                "tick_by_tick": s.tickByTick,
                "snapshots": s.snapshots,
                "pnl": s.pnl + s.pnlSingle,
            },
            "streams_refused": c.subscriptionsRefused,
            # IB's error codes, less the routine end-of-scan 162s (``routine``).
            "errors": _less_routine(
                {str(e.code): e.count for e in c.errors}, "162", self.scanner_cancels
            ),
            "routine": {"162_scanner_cancelled": self.scanner_cancels},
            "warnings": {str(w.code): w.count for w in c.warnings},
        }


ib_connection = IBConnection()
