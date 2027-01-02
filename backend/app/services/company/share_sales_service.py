"""Did a company file to sell shares? Asked of the SEC itself (``agents/sec.py``), one company at a time.

Not part of the news feed: this looks back, so a backend that was off when the filing came still finds it. Needs
``SEC_USER_AGENT``. An answer is kept a minute. No IB."""

import asyncio
import os
from datetime import datetime
from typing import Any

import httpx

from app.core import clock
from app.core.errors import MarketDataError, NotFoundError
from app.core.market_calendar import NY

KEEP_S = 60.0
TRIES = 3  # the SEC answers 502 now and then
PAUSE_S = 1.0
HOW = "the SEC isn't asked: set SEC_USER_AGENT in .env"


class ShareSalesService:
    def __init__(self) -> None:
        self._edgar: Any = None  # agents.sec.Edgar, imported when first asked
        self._one = asyncio.Lock()  # the reader spaces its requests, which works one at a time
        self._kept: dict[tuple[str, datetime], tuple[float, list[dict]]] = {}

    async def get(self, symbol: str, since: datetime) -> dict:
        """The company's filings after ``since`` (New York time without an offset), newest first."""
        since = since if since.tzinfo else since.replace(tzinfo=NY)
        contact = os.environ.get("SEC_USER_AGENT", "").strip()
        if not contact:
            raise MarketDataError(HOW)
        async with self._one:
            now = clock.monotonic()
            self._kept = {k: v for k, v in self._kept.items() if now - v[0] < KEEP_S}
            if (symbol, since) not in self._kept:
                self._kept[symbol, since] = (now, await self._ask(contact, symbol, since))
            filings = self._kept[symbol, since][1]
        return {"symbol": symbol, "since": since.isoformat(), "filings": filings}

    async def _ask(self, contact: str, symbol: str, since: datetime) -> list[dict]:
        if self._edgar is None:
            from agents.sec import Edgar

            self._edgar = Edgar(contact)
        for left in reversed(range(TRIES)):
            try:
                found = await self._edgar.share_sales(symbol, since)
                break
            except (httpx.HTTPError, SyntaxError, ValueError) as e:  # SyntaxError: not XML
                refused = isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500
                if refused or not left:
                    raise MarketDataError(
                        f"the SEC can't be read: {type(e).__name__}: {e}"[:200]
                    ) from e
            await asyncio.sleep(PAUSE_S)
        if found is None:
            raise NotFoundError(f"{symbol}: not on the SEC's list, or too many filings to read")
        return [{"form": form, "time": when.isoformat()} for form, when in found]

    async def aclose(self) -> None:
        if self._edgar is not None:
            await self._edgar.aclose()
            self._edgar = None


share_sales_service = ShareSalesService()
