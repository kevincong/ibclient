"""Is the live market-data feed ours, or has another login taken it? Probes for a competing session.

IBKR streams a username's market data to one session at a time; when the
same username is logged in elsewhere (e.g. the IBKR mobile app) quotes go
delayed/frozen and historical data + the scanner are refused. ib_connection
keeps the flag; this module actively probes it: a fresh SPY quote plus a
small SPY history request. Shared by the backend's /health and the MCP
server's get_status, which run in separate processes with separate sessions.
"""

import asyncio
import logging
import time
from datetime import datetime

from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection
from app.core.ib.market_data import depth_lines, market_data
from app.core.ib.market_data import lines as market_data_lines
from app.core.market_calendar import NY
from app.services.market.market_service import market_service

log = logging.getLogger(__name__)

PROBE_LOST_SECONDS = 15.0  # while the feed isn't ours
PROBE_LIVE_SECONDS = 60.0  # while it is
# While TWS has lost IB's servers (1100) a probe proves nothing: its history request only times out, and the
# cancel draws IB error 366. 12-10 00:15-07:35: ~500 an hour at the 15 s pace. Slow, not off: a missed 1102
# would otherwise leave the feed flagged until a reconnect.
PROBE_SERVER_DOWN_SECONDS = 300.0
PROBE_SETTLE_SECONDS = 2.0  # wait for a competing-session error on a fresh request
CONFIRM_MIN_SECONDS = 15.0  # at most one confirmation probe per this many seconds

_last_probe = float("-inf")  # probe right away after a (re)start
_last_confirm = float("-inf")
_confirm_task: asyncio.Task | None = None


def market_data_status() -> dict:
    """The feed state as reported by /health and MCP get_status. ``live`` is
    false while another session (e.g. the IBKR mobile app on the same username)
    holds the live market data, and while this process has no link to IB
    (TWS down, connected but not answering, or TWS cut off from IB's servers);
    prices are then delayed/frozen or absent."""
    competing = not ib_connection.market_data_live
    lost_at = ib_connection.data_lost_since
    # Without a link nothing is live, whatever the competing-session flag says.
    link_down = (
        ["tws"]
        if not ib_connection.connected
        else ["tws_unresponsive"]
        if not ib_connection.responsive
        else ["ib_server"]
        if not ib_connection.server_connected
        else []
    )
    return {
        "live": not competing and not link_down,
        "competing_since": (
            datetime.fromtimestamp(lost_at, NY).isoformat(timespec="seconds")
            if lost_at and competing
            else None
        ),
        # Why it isn't live. A competing session blocks "quotes" (live prices
        # are delayed/frozen) and/or "historical" (bars and scanner refused);
        # "tws" = no connection to TWS, "tws_unresponsive" = connected but TWS
        # answers nothing (hung), "ib_server" = TWS has lost IB's servers.
        "blocked": link_down + (sorted(ib_connection.data_lost_reasons) if competing else []),
        # Streaming quote lines this process holds, of its IB_MAX_MKT_LINES budget.
        "lines": {"used": market_data_lines.used(), "limit": market_data_lines.limit},
        # Market-depth lines (IBKR allows 3 per account); limit < 3 = lowered after IB refused one.
        "depth_lines": {
            "used": depth_lines.used(),
            "limit": depth_lines.limit,
            "refusals": depth_lines.episode_refusals,  # IB 309s in the current episode
            "backoff_s": depth_lines.backoff,
        },
    }


def probe_due() -> bool:
    """Whether a probe is due: every 60 s while the feed is ours, 15 s while it isn't (or a
    heartbeat went unanswered), 5 min while TWS has lost IB's servers; never while disconnected."""
    healthy = ib_connection.market_data_live and ib_connection.heartbeat_misses == 0
    every = (
        PROBE_SERVER_DOWN_SECONDS
        if not ib_connection.server_connected
        else PROBE_LIVE_SECONDS
        if healthy
        else PROBE_LOST_SECONDS
    )
    return ib_connection.connected and time.monotonic() - _last_probe > every


def schedule_probe() -> None:
    """Fire-and-forget probe when one is due (for /health polling)."""
    global _last_probe
    if probe_due():
        _last_probe = time.monotonic()
        asyncio.get_running_loop().create_task(probe())


async def probe_if_due() -> None:
    """Probe and wait for the answer when one is due (for on-demand status)."""
    global _last_probe
    if probe_due():
        _last_probe = time.monotonic()
        await probe()


def confirm_suspect() -> None:
    """A competing-session hint arrived (ib_connection.data_suspect_callbacks):
    probe now with a fresh SPY request, which flags the feed only if IB
    confirms (10197 on SPY's request, a delayed SPY quote, or history refused).
    Rate-limited, so stray hints can't turn into request churn."""
    global _last_confirm, _confirm_task, _last_probe
    now = time.monotonic()
    if (_confirm_task and not _confirm_task.done()) or now - _last_confirm < CONFIRM_MIN_SECONDS:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # no loop (e.g. a sync test): the periodic probe covers it
        return
    _last_confirm = _last_probe = now
    _confirm_task = loop.create_task(probe(fresh=True))


ib_connection.data_suspect_callbacks.append(confirm_suspect)


async def probe(fresh: bool = False) -> None:
    """Fresh SPY quote + history: sets or clears the competing-session flag.
    ``fresh``: re-request SPY even while the feed counts as live (to confirm
    a hint). First a heartbeat: if TWS doesn't answer it, the quote and
    history would only wait out their timeouts, so they're skipped."""
    if await ib_connection.heartbeat() is False:
        return
    if fresh or not ib_connection.market_data_live:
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
        # (error 162/165 "different IP address"). IB's strict history pacing covers bars of
        # 30 s and less, so a 1-min request every probe stays clear of it.
        await market_service.get_history("SPY", "1 min", "1800 S", False)
        await asyncio.sleep(PROBE_SETTLE_SECONDS)  # let a 10197/162/165 arrive
        if (
            lost_before
            and not ib_connection.market_data_live
            and ib_connection.data_competing_at == signal_before
            and not (
                quote.get("data_type") in ("delayed", "delayed-frozen")
                and quote.get("bid") is not None
                and quote.get("ask") is not None
            )
        ):
            # Fresh quote + history drew no competing-session error and no
            # delayed prices: nobody else holds the feed. (Between sessions
            # there's no live tick to prove it positively.)
            ib_connection.note_live_data()
    except Exception as e:  # probe only; callers must not fail
        log.debug("market data probe failed: %s", e)
