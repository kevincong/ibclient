import asyncio
import re
import time
import xml.etree.ElementTree as ET

from ib_async import ScannerSubscription, TagValue

from app.core.config import load_config
from app.core.errors import BadRequestError, MarketDataError, UpstreamTimeoutError
from app.core.ib.ib_connection import ib_connection, ib_request, is_scanner_cancel

# IB's US stock scanner locations (STK.US = every US venue incl. OTC/pink;
# MAJOR = NYSE/Nasdaq/Arca/...; MINOR = OTC).
LOCATIONS = ("STK.US", "STK.US.MAJOR", "STK.US.MINOR")
_SCAN_CODE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,63}$")
_FILTER_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]{1,63}$")
_FILTER_VALUE = re.compile(r"^[A-Za-z0-9_.,:+-]{1,64}$")
NOT_REFUSALS = (165, 492)  # nothing matched; results of exchanges without a subscription left out
SCAN_CODES_TTL = 24 * 3600  # IB's scanner catalogue changes rarely; it is a 2 MB XML


def parse_scan_codes(xml: str) -> list[dict]:
    """The stock scan codes in IB's scanner parameters XML, in IB's order."""
    rows: dict[str, dict] = {}
    for scan in ET.fromstring(xml).iter("ScanType"):
        code = scan.findtext("scanCode") or ""
        if code and "STK" in (scan.findtext("instruments") or "").split(","):
            rows.setdefault(code, {"code": code, "name": scan.findtext("displayName") or code})
    return list(rows.values())


class WatchlistService:
    def __init__(self):
        # IBKR allows a limited number of concurrent scanner subscriptions;
        # serialize them so bursts of requests don't trip the limit.
        self._scanner_lock = asyncio.Lock()
        self._scan_codes: tuple[float, list[dict]] | None = None

    def reload_config(self):
        """Reload configuration from file."""
        load_config(force_reload=True)

    def get_watchlist(self, name: str) -> list:
        """Symbols in the named watchlist (e.g. 'rsi'); empty if unknown."""
        return self.get_all_watchlists().get(name, [])

    def get_all_watchlists(self) -> dict:
        """All configured watchlists."""
        return load_config().get("watchlists", {})

    def list_watchlist_names(self) -> list:
        """Available watchlist names."""
        return list(self.get_all_watchlists().keys())

    async def _scan(
        self, scan_code: str, limit: int, location: str, filters: dict[str, str] | None = None
    ) -> list:
        """Run an IBKR market scanner and return ranked, de-duplicated symbols.
        ``filters`` are IB scanner filter tags (``priceAbove``: ``5`` ...)."""
        tags = [TagValue(k, v) for k, v in (filters or {}).items()]
        async with self._scanner_lock:
            ib = ib_connection.get_ib()
            sub = ScannerSubscription(
                instrument="STK",
                locationCode=location,
                scanCode=scan_code,
                numberOfRows=limit,
            )
            refused: dict[int, str] = {}

            def on_error(req_id, code, text, *_):
                if code in NOT_REFUSALS or 2100 <= code < 2200 or is_scanner_cancel(code, text):
                    return
                refused.setdefault(req_id, f"{code}: {text}")

            ib.errorEvent += on_error
            try:
                scan_data = await ib_request(
                    ib.reqScannerDataAsync(sub, [], tags), f"{scan_code} scanner"
                )
            except UpstreamTimeoutError:
                raise
            except Exception as e:
                raise MarketDataError(f"Scanner request failed: {e}") from e
            finally:
                ib.errorEvent -= on_error
            # ib_async ends a refused scan with an empty list, as one that found nothing.
            if why := refused.get(getattr(scan_data, "reqId", None)):
                raise MarketDataError(f"IB refused the {scan_code} scan ({why})")
            return list(dict.fromkeys(row.contractDetails.contract.symbol for row in scan_data))

    async def get_most_active(self, limit: int = 20, location: str = "STK.US.MAJOR") -> list:
        """IBKR's most-active US stocks, ordered by scanner ranking."""
        return await self._scan("MOST_ACTIVE", limit, location)

    async def get_top_trade_rate(self, limit: int = 20, location: str = "STK.US") -> list:
        """IBKR's 'Top Trade Rate' US stocks, ordered by scanner ranking."""
        return await self._scan("TOP_TRADE_RATE", limit, location)

    async def scan(
        self,
        scan_code: str,
        limit: int = 20,
        location: str = "STK.US.MAJOR",
        filters: dict[str, str] | None = None,
    ) -> list:
        """Any IB stock scanner (see :meth:`scan_codes`), ranked symbols only:
        IB's rows carry no values (no gap %, no relative volume). Validated
        here so a typo is a 400, not an IB error."""
        if not _SCAN_CODE.match(scan_code):
            raise BadRequestError(f"Invalid scan code {scan_code!r}")
        if location not in LOCATIONS:
            raise BadRequestError(f"location must be one of {', '.join(LOCATIONS)}")
        for name, value in (filters or {}).items():
            if not _FILTER_NAME.match(name) or not _FILTER_VALUE.match(value):
                raise BadRequestError(f"Invalid scanner filter {name}={value}")
        return await self._scan(scan_code, limit, location, filters)  # codes are case-sensitive

    async def scan_codes(self) -> list[dict]:
        """IB's stock scan codes with display names (cached a day)."""
        if self._scan_codes and time.monotonic() - self._scan_codes[0] < SCAN_CODES_TTL:
            return self._scan_codes[1]
        async with self._scanner_lock:
            ib = ib_connection.get_ib()
            xml = await ib_request(ib.reqScannerParametersAsync(), "scanner parameters", 60)
        codes = parse_scan_codes(xml)
        self._scan_codes = (time.monotonic(), codes)
        return codes


watchlist_service = WatchlistService()
