"""Alert when the backend has had no link to IB for a while.

TWS quits or loses IB's servers overnight (its daily restart, a crash, an
expired login) and nothing trades until it's back, but the dashboard banner
only helps someone looking at it. This posts one desktop notification (and a
log warning) once an outage has lasted ``IB_LINK_ALERT_MINUTES`` (default 10;
0 turns it off), and another when the link is back. Runs in the backend only,
not the MCP servers, so one outage gives one alert.
"""

import asyncio
import contextlib
import logging
import os
import shutil
import sys
import time
from collections.abc import Awaitable, Callable

from app.core.ib_connection import ib_connection

log = logging.getLogger(__name__)

CHECK_SECONDS = 30.0
TITLE = "ibclient"


def alert_after_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("IB_LINK_ALERT_MINUTES", "10"))) * 60
    except ValueError:
        return 600.0


async def desktop_notify(title: str, message: str) -> None:
    """macOS Notification Center via osascript (arguments, no shell); elsewhere
    the log warning is the alert."""
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return
    script = f"display notification {_quote(message)} with title {_quote(title)}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            script,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), 10)
    except Exception as e:  # an alert must never take the backend down
        log.warning("desktop notification failed: %s", e)


def _quote(text: str) -> str:
    """An AppleScript string literal."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _what_is_down() -> str:
    if not ib_connection.connected:
        return "The backend is not connected to TWS"
    return "TWS has lost its connection to IB's servers"


class LinkAlert:
    """One alert per outage, after it has lasted ``after_s``; one when it ends."""

    def __init__(self, notify: Callable[[str, str], Awaitable[None]], after_s: float):
        self.notify = notify
        self.after_s = after_s
        self.alerted_for: float | None = None  # link_down_since of the outage alerted on

    async def check(self, now: float | None = None) -> str | None:
        """Returns the message sent, if any."""
        now = time.time() if now is None else now
        down = ib_connection.link_down_since
        if down is None:
            if self.alerted_for is None:
                return None
            minutes = (now - self.alerted_for) / 60
            self.alerted_for = None
            msg = f"Link to IB restored after {minutes:.0f} min."
            log.info(msg)
            await self.notify(TITLE, msg)
            return msg
        if self.alerted_for == down or now - down < self.after_s:
            return None
        self.alerted_for = down
        msg = (
            f"{_what_is_down()} for {(now - down) / 60:.0f} min: no live data, algos paused. "
            "Broker-side stops stay at IB."
        )
        log.warning(msg)
        await self.notify(TITLE, msg)
        return msg


async def run(notify: Callable[[str, str], Awaitable[None]] = desktop_notify) -> None:
    """The backend's background check (main.py lifespan)."""
    after = alert_after_seconds()
    if after <= 0:
        return
    alert = LinkAlert(notify, after)
    while True:
        with contextlib.suppress(Exception):
            await alert.check()
        await asyncio.sleep(CHECK_SECONDS)
