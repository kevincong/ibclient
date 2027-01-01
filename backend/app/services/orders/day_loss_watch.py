"""Reads the account's daily P&L every few seconds for the day loss limit (``app/core/orders/day_loss.py``).
Only the backend runs it; the MCP servers read what it found."""

import asyncio
import logging

from app.core.ib.ib_connection import ib_connection
from app.core.orders import day_loss
from app.services.account_service import account_service

log = logging.getLogger(__name__)
EVERY_S = 10.0


async def check() -> None:
    if ib_connection.connected and ib_connection.server_connected:
        pnl = await account_service.get_pnl()
        day_loss.update(pnl, await account_service.get_account_summary())


async def run() -> None:
    failing = False
    while day_loss.LIMIT_PCT > 0:
        try:
            await check()
            failing = False
        except Exception as e:  # it must outlive anything a read can do
            if not failing:
                log.warning("day loss limit: the account can't be read (%s)", e)
            failing = True
        await asyncio.sleep(EVERY_S)
