"""``BackendClient``: the algos' async HTTP client for the FastAPI backend.

Every algo drives the backend over HTTP; none opens its own IBKR connection
(the backend holds the single IB session, market data and risk state).
"""

import asyncio
import functools
import os
import uuid
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

import httpx

from app.core import clock
from app.core.orders.order_tags import algo_ref
from utils.ledger import OwnershipLedger
from utils.market_hours import now_ny

DETAIL_CHARS = 200  # of the backend's error detail, in a log line


def describe(error: Exception) -> str:
    """One log line for a failed request. httpx's own text for an HTTP error is two lines, the
    second a link to MDN, which then became the run log's last line and so what an error alert
    quoted (news_sentiment 2026-12-03: every 504 on /news/headlines). An HTTP error reads
    ``HTTPStatusError: 504 Gateway Timeout: <the backend's detail>`` instead."""
    if isinstance(error, httpx.HTTPStatusError):
        r = error.response
        line = f"HTTPStatusError: {r.status_code} {r.reason_phrase}".rstrip()
        try:
            detail = r.json().get("detail")
        except Exception:
            detail = None
        if detail:
            line += ": " + " ".join(str(detail).split())[:DETAIL_CHARS]
        return line
    text = f"{type(error).__name__}: {error}"
    return " ".join(text.split()) if "\n" in text else text


BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8000")

DATA_LIVE_CACHE_SECONDS = 5.0
KEEPALIVE_SECONDS = 3.0  # below the backend's 5 s keep-alive timeout
# A POST waits longer than the backend's slowest order: a 15 s contract lookup, then up to 20 s for
# the fill (wait_fill). A POST whose answer is lost anyway is resent with the same X-Request-Id, and
# the backend answers what the first one did instead of placing again (app/core/idempotency.py).
POST_TIMEOUT_SECONDS = 45.0
POST_RESENDS = 2
POST_RESEND_PAUSE = 1.0
# cancel_confirmed: how long a cancel is waited for, polled this often (the backend answers a
# cancel as soon as it is sent, before IB confirms it)
CANCEL_CONFIRM_SECONDS = 3.0
# cancel: a request the backend can't take (it restarts, TWS is away) is sent again for this long
CANCEL_SEND_SECONDS = 10.0
CANCEL_SEND_PAUSE = 1.0
STOP_FAIL_PCT = 0.005  # this far past the stop ...
STOP_FAIL_SECONDS = (
    20.0  # ... for this long: a working stop has filled long before (``stop_failed``)
)
CANCEL_POLL_SECONDS = 0.25
ORDER_DONE_STATES = {"Cancelled", "ApiCancelled", "Inactive", "Filled"}
# open_orders_answered: asks this many times, this many seconds apart (~1 min)
OPEN_ORDERS_TRIES = 12
OPEN_ORDERS_PAUSE = 5.0
# owned_positions_answered: seconds between its reads (a startup without TWS: no limit)
POSITIONS_PAUSE = 5.0
# A GET that keeps failing (the backend without IB over a weekend: 1,755 identical lines
# from one algo, 2026-11-27..29) is logged once, then once per this many seconds, then
# once when it answers again.
REPEAT_LOG_SECONDS = 900.0


# IB order states that mean "no longer working and never will be".
DEAD_ORDER_STATES = frozenset({"Cancelled", "ApiCancelled", "Inactive"})


# FIX PEGGED: an IB adjustable stop after IB turned it into a trail, as TWS then reports it
TRAIL_TYPES = ("TRAIL", "TRAIL LIMIT", "FIX PEGGED")


def is_trail(order: dict) -> bool:
    """An open-order row is a trailing stop."""
    return str(order.get("orderType", "")).upper() in TRAIL_TYPES


def _is_stock(row: dict) -> bool:
    """Backend position / order rows carry ``secType``; rows without one
    (older backends) are stock."""
    return row.get("secType", "STK") == "STK"


def order_work(fn):
    """Marks an algo's or the client's method whose steps belong together (send, wait, cancel the
    rest, record the fill; cancel a stop, place its replacement): ``run_algo`` lets it finish before
    it stops the algo. A stop in between left a fill in no ledger, or a position without a stop."""

    @functools.wraps(fn)
    async def whole(self, *args, **kwargs):
        client = self if isinstance(self, BackendClient) else self.backend
        client.orders_in_progress += 1
        try:
            return await fn(self, *args, **kwargs)
        finally:
            client.orders_in_progress -= 1

    return whole


class BackendClient:
    """Async HTTP client for the FastAPI backend.

    All methods log failures through the algo's logger and return None/empty
    instead of raising, so a transient backend error never kills a trading
    loop — each algo's cycle decides how to degrade.
    """

    def __init__(
        self,
        log: Callable[[str], None],
        base_url: str = BACKEND_URL,
        owner: str | None = None,
        ledger: bool = True,
    ) -> None:
        """``owner``: the algo's key. Its orders are tagged ``algo:<owner>``
        (IB orderRef) and its fills recorded in an OwnershipLedger.
        ``ledger=False`` keeps the tag but no share ledger: the ledger is
        keyed by stock symbol, so an options algo — whose positions share
        their underlying's symbol — tracks its trades itself."""
        self.log, self.owner = log, owner
        self._size: tuple[date | None, float] = (None, 1.0)  # ``size_today``'s answer
        self._past_stop: dict[str, float] = {}  # symbol -> since when the price is past its stop
        self.orders_in_progress = 0  # ``order_work`` running now; ``run_algo`` waits for 0
        self._data_live, self._data_checked_at = True, float("-inf")
        self.ledger = OwnershipLedger(owner) if owner and ledger else None
        # path -> [first failure (monotonic), failures, last logged (monotonic)]
        self._failing: dict[str, list[float]] = {}
        self._last_positions: dict[str, dict] = {}
        self.close_order: dict[str, int] = {}  # symbol -> the order of its last accepted close
        self._flat_on_close: set[str] = set()  # symbols whose last close found no position
        # Sent with every request (not baked into the client), so the tag
        # survives anything that swaps self.http.
        self.headers = {"X-Order-Ref": algo_ref(owner)} if owner else {}
        # Drop idle connections before uvicorn does (it closes them after 5 s;
        # httpx's default keep-alive is also 5 s, so a ~5 s poll races it).
        self.http = httpx.AsyncClient(
            base_url=base_url, timeout=30.0, limits=httpx.Limits(keepalive_expiry=KEEPALIVE_SECONDS)
        )

    async def aclose(self) -> None:
        await self.http.aclose()

    # --- raw verbs ---

    async def get(
        self,
        path: str,
        params: dict | None = None,
        quiet: bool = False,
        unknown: dict | None = None,
    ) -> dict | None:
        """``quiet``: the caller polls fast and reports failures itself. ``unknown``: what a 404 returns,
        which is an answer then (there is no such stock), not a failure.

        A GET that loses its connection before any answer (``httpx.ReadError``
        and friends) is sent once more at once. The usual cause is a race,
        not an outage: the backend (uvicorn) closes a kept-alive connection
        after 5 idle seconds, so a client polling every ~5 s reused one the
        server was just closing (6 of 84 requests at a 5.0 s period, none at
        4.0 s, measured 2026-11-23). ``KEEPALIVE_SECONDS`` removes the race;
        the retry covers a restart. GETs are safe to repeat; POSTs (orders)
        are never retried.

        A path that keeps failing is logged on its first failure, then at most once
        per ``REPEAT_LOG_SECONDS`` with the count, and once when it answers again."""
        for attempt in (1, 2):
            try:
                r = await self.http.get(path, params=params, headers=self.headers)
                r.raise_for_status()
                data = r.json()
            except (httpx.ReadError, httpx.RemoteProtocolError) as e:
                if attempt == 1:
                    continue
                error = e
            except httpx.HTTPStatusError as e:
                if unknown is not None and e.response.status_code == 404:
                    return unknown
                error = e
            except Exception as e:
                error = e
            else:
                self._answered(path)
                return data
            if not quiet:
                self._failed(path, error)
            return None
        return None

    def _failed(self, path: str, error: Exception) -> None:
        now = clock.monotonic()
        state = self._failing.get(path)
        text = describe(error)
        if state is None:
            self._failing[path] = [now, 1, now]
            self.log(f"GET {path} failed: {text}")
            return
        state[1] += 1
        if now - state[2] >= REPEAT_LOG_SECONDS:
            state[2] = now
            self.log(
                f"GET {path} failed {int(state[1])} times in {(now - state[0]) / 60:.0f} min "
                f"(repeats not logged), last: {text}"
            )

    def _answered(self, path: str) -> None:
        state = self._failing.pop(path, None)
        if state is not None and state[1] > 1:
            self.log(
                f"GET {path} answers again after {int(state[1])} failures over "
                f"{(clock.monotonic() - state[0]) / 60:.0f} min"
            )

    @order_work
    async def _send_post(self, path: str, payload: dict | None = None) -> httpx.Response:
        """POST once, as far as the backend is concerned: a request that never connected is sent
        again as it was, and one whose answer was lost (timeout, dropped connection) is resent
        marked ``X-Request-Retry``, so the backend returns the first one's answer, or a 409 when it
        doesn't know it, rather than placing a second order. Raises the last error."""
        headers = {**self.headers, "X-Request-Id": uuid.uuid4().hex}
        error: Exception | None = None
        for attempt in range(POST_RESENDS + 1):
            try:
                return await self.http.post(
                    path, json=payload, headers=headers, timeout=POST_TIMEOUT_SECONDS
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                error = e  # never reached the backend
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as e:
                error = e
                headers["X-Request-Retry"] = "1"  # it may have run
            if attempt < POST_RESENDS:
                self.log(f"POST {path}: {describe(error)}; resending with the same request id")
                await asyncio.sleep(POST_RESEND_PAUSE)
        assert error is not None
        raise error

    async def post(self, path: str, payload: dict | None = None) -> dict | None:
        try:
            r = await self._send_post(path, payload)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            self.log(f"POST {path} failed: {describe(e)}")
            return None

    # --- market data ---

    async def quote(self, symbol: str) -> dict | None:
        """Live bid/ask/last/spread_pct; None when the endpoint fails."""
        data = await self.get(f"/market/quote/{symbol}")
        if data and data.get("success"):
            return data.get("data")
        return None

    async def ticks(self, symbol: str, since: int = 0) -> dict | None:
        """Tick-by-tick quotes and trades after sequence ``since`` (starts the
        stream); None when the endpoint fails (e.g. the 2-symbol budget is full)."""
        data = await self.get(f"/market/ticks/{symbol}", params={"since": since}, quiet=True)
        if data and data.get("success"):
            return data.get("data")
        return None

    async def price(self, symbol: str) -> float | None:
        data = await self.get(f"/market/price/{symbol}")
        if not data or not data.get("success"):
            return None
        price = data["data"].get("price")
        return float(price) if price and price > 0 else None

    async def depth(self, symbol: str, num_rows: int = 5, quiet: bool = False) -> dict | None:
        """Level 2 book snapshot ({bids: [{price,size}], asks: [...]}) or None.

        Requires an IBKR market-depth subscription on the backend's account;
        without one the endpoint 500s and this returns None every call."""
        data = await self.get(f"/market/depth/{symbol}", {"num_rows": num_rows}, quiet=quiet)
        if data and data.get("success"):
            return data.get("data")
        return None

    async def contract_info(self, symbol: str, unknown: dict | None = None) -> dict | None:
        """Static contract facts (stockType, industry, category); None on failure. ``unknown``: the
        answer when IB knows no such stock, for a caller to whom that is no failure."""
        none = None if unknown is None else {"success": True, "data": unknown}
        data = await self.get(f"/market/contract/{symbol}", unknown=none)
        return data.get("data") if data and data.get("success") else None

    async def market_data_live(self) -> bool:
        """Is the backend getting live market data? False while another
        session on the same IBKR username (e.g. the mobile app) holds it, or
        when the backend can't be reached. Cached a few seconds; logs only
        when the state changes."""
        now = clock.monotonic()
        if now - self._data_checked_at > DATA_LIVE_CACHE_SECONDS:
            health = await self.get("/health")
            live = bool(((health or {}).get("market_data") or {}).get("live", health is not None))
            if live != self._data_live:
                self.log(
                    "market data live again: entries and software stops resume"
                    if live
                    else "market data NOT live (competing session, e.g. IBKR mobile app?): "
                    "pausing new entries and software stops"
                )
            self._data_live, self._data_checked_at = live, now
        return self._data_live

    async def flow(self, symbol: str, seconds: float = 60.0) -> dict | None:
        """Buy- vs sell-initiated volume over the last ``seconds``; None on failure."""
        data = await self.get(f"/market/flow/{symbol}", params={"seconds": seconds})
        return data.get("data") if data and data.get("success") else None

    async def rvol(self, symbol: str, use_rth: bool = True) -> float | None:
        """Time-of-day relative volume (1.0 = a normal day so far); None on
        failure. ``use_rth=False`` compares extended-hours volume too."""
        data = await self.get(
            f"/market/rvol/{symbol}", params={"use_rth": "true" if use_rth else "false"}
        )
        value = (data.get("data") or {}).get("rvol") if data and data.get("success") else None
        return float(value) if value is not None else None

    async def ssr(self, symbol: str) -> bool | None:
        """Is shorting ``symbol`` under SEC Rule 201 today (the next trading
        day while the market is shut)? True / False, None when unknown (a
        missing daily bar) or the backend can't be asked: a caller gating
        shorts treats None as restricted."""
        data = await self.get(f"/market/ssr/{symbol}")
        value = (data.get("data") or {}).get("restricted") if data and data.get("success") else None
        return bool(value) if value is not None else None

    async def size_today(self) -> float:
        """What the allocator (``app/core/allocator.py``, set on the dashboard) multiplies this algo's usual
        size by today: ``dollars = NOTIONAL * await self.backend.size_today()``. For new positions only: no
        exit or stop may depend on it. Asked once a day, so all of a day's purchases have one size: 1 if it
        isn't answered then."""
        day = now_ny().date()
        if self.owner and self._size[0] != day:
            answer = await self.get(f"/allocator/size/{self.owner}", quiet=True)
            data = (answer or {}).get("data") or {}
            known = isinstance(data.get("size"), int | float)
            self._size = (day, float(data["size"]) if known else 1.0)
            if self._size[1] != 1:
                self.log(f"allocator: size x {self._size[1]:g} today ({data.get('why')})")
        return self._size[1] if self.owner else 1.0

    async def fundamentals(self, symbol: str, quarters: int = 4) -> dict | None:
        """What ``symbol``'s company had reported before today (revenue, profit, cash, shares ...,
        ``app/core/company/fundamentals.py``); None for a fund, a company without reports, or when the
        backend can't be asked: a caller that filters on a figure treats None as unknown."""
        data = await self.get(f"/fundamentals/{symbol}", params={"quarters": quarters}, unknown={})
        return data["data"] if data and data.get("success") else None

    async def short_interest(self, symbol: str) -> dict | None:
        """Shares sold short at FINRA's last count (``short_shares``, ``days_to_cover``,
        ``change``: None after a split);
        None when unknown or the backend can't be asked."""
        data = await self.get(f"/short-interest/{symbol}", unknown={})
        return data["data"] if data and data.get("success") else None

    async def next_earnings(self, symbol: str) -> dict | None:
        """When the company reports next (``date``, ``when``, ``days_away``; ``date`` None = none
        expected within ``horizon``). None when there is no calendar or the backend can't be asked:
        a caller that avoids results treats that as unknown, not as "none"."""
        data = await self.get(f"/earnings/{symbol}", unknown={})
        return data["data"] if data and data.get("success") else None

    async def executions(self) -> list[dict] | None:
        """Today's stock fills with commissions; None (not []) when
        unreachable so callers can tell "no fills" from "couldn't ask".
        Option fills are left out: they share the underlying's symbol and
        would be matched to the algo's stock trades."""
        data = await self.get("/orders/executions")
        if not data or not data.get("success"):
            return None
        return [e for e in data.get("data", []) if _is_stock(e)]

    async def history(
        self,
        symbol: str,
        bar_size: str,
        duration: str,
        use_rth: bool,
        adjusted: bool = False,
        quotes: bool = False,
        index: str | None = None,
    ) -> list[dict]:
        """Bars, oldest first. ``adjusted``: dividend-adjusted (total return).
        ``index``: the symbol is an index on that exchange (VIX: ``CBOE``).
        ``quotes``: IB BID_ASK bars (open / close = the bar's average bid / ask,
        high = its highest ask, low = its lowest bid)."""
        params = {
            "bar_size": bar_size,
            "duration": duration,
            "use_rth": "true" if use_rth else "false",
        }
        if adjusted:
            params["adjusted"] = "true"
        if quotes:
            params["quotes"] = "true"
        if index:
            params["index"] = index
        data = await self.get(f"/market/history/{symbol}", params=params)
        if not data or not data.get("success"):
            return []
        return data.get("data", [])

    # --- account state ---

    async def positions_or_none(self) -> dict[str, dict] | None:
        """All broker positions keyed by symbol (source of truth for holdings),
        including other algos' and manual ones; None (not {}) when unreachable,
        so callers can tell "nothing held" from "couldn't ask"."""
        data = await self.get("/positions/")
        if not data or not data.get("success"):
            return None  # unknown: never sync the ledger against this
        # Stock only: an option on the same underlying (e.g. AAPL calls) must
        # not overwrite or pose as the AAPL stock row the algos manage.
        positions = {p["symbol"]: p for p in data.get("data", []) if _is_stock(p)}
        if self.ledger is not None:
            self.ledger.sync(positions)
        self._last_positions = positions
        return positions

    async def positions(self) -> dict[str, dict]:
        """``positions_or_none`` that keeps the last good snapshot through a failed read. Kept
        for private algos; the shipped ones don't use it: a position opened since that snapshot
        looks closed, and a first read that fails looks flat."""
        positions = await self.positions_or_none()
        if positions is None:
            self.log("positions read failed; using the last good snapshot")
            return self._last_positions
        return positions

    async def owned_positions(self) -> dict[str, dict] | None:
        """Only the positions this algo opened (capped at its own shares).
        Without an owner: all positions. None when unreachable, as
        ``positions_or_none``: an older answer instead would miss a position
        opened since, and the algo would cancel its stop and forget it."""
        positions = await self.positions_or_none()
        if positions is None or self.ledger is None:
            return positions
        return self.ledger.owned(positions)

    async def owned_positions_answered(self) -> dict[str, dict]:
        """``owned_positions`` asked again until the backend answers: what a restart adopts. It is
        read once, so a failed read taken for "nothing held" left the positions unmanaged for the
        whole run (and dual momentum bought a second time). No limit: without TWS (a weekend
        start) there is nothing to do but wait, and broker stops keep working."""
        waiting = False
        while (positions := await self.owned_positions()) is None:
            if not waiting:
                self.log("positions unreadable: waiting for them before anything else")
                waiting = True
            await asyncio.sleep(POSITIONS_PAUSE)
        return positions

    def cap_owned(self, symbol: str, shares: float) -> None:
        """After one of this algo's broker stops / trails sold part or all of a position: it now
        owns at most ``shares`` of ``symbol`` (``OwnershipLedger.cap``). No ledger: nothing."""
        if self.ledger is not None:
            self.ledger.cap(symbol, shares)

    def _record_fill(self, symbol: str, action: str, filled: float) -> None:
        if self.ledger is not None and filled:
            self.ledger.add(symbol, filled if action == "BUY" else -filled)

    async def open_orders(self) -> list[dict] | None:
        """Open stock orders; None (not []) when the backend couldn't be asked: a
        restart that read a failed read as "no stop working" placed a second
        full-size stop. Option / combo orders share the underlying's symbol, so
        they're left out: an algo reconciling "its" symbol's orders must never
        cancel or count an options order."""
        data = await self.get("/orders/open")
        if not data or not data.get("success"):
            return None
        return [o for o in data.get("data", []) if _is_stock(o)]

    async def open_orders_answered(self) -> list[dict]:
        """``open_orders`` asked again until the backend answers; raises after
        OPEN_ORDERS_TRIES (a restart's reconcile then stops the algo rather than guess
        what is working)."""
        for attempt in range(OPEN_ORDERS_TRIES):
            orders = await self.open_orders()
            if orders is not None:
                return orders
            if attempt + 1 < OPEN_ORDERS_TRIES:
                await asyncio.sleep(OPEN_ORDERS_PAUSE)
        raise RuntimeError(
            f"open orders unreadable after {OPEN_ORDERS_TRIES} tries: not adopting positions without "
            "knowing which stops already work"
        )

    async def adopt_exit_order(
        self, symbol: str, orders: list[dict], action: str = "SELL"
    ) -> dict | None:
        """After a restart: this algo's own ``action`` stop / trail still working on ``symbol``
        among ``orders`` (a trail first, else the tightest stop), any others cancelled: two
        live ones would over-close. None when none works. One already being cancelled doesn't
        count."""
        mine = [
            o
            for o in orders
            if o.get("symbol") == symbol
            and str(o.get("action", "")).upper() == action
            and o.get("orderRef") == self.headers.get("X-Order-Ref")
            and str(o.get("orderType", "")).upper() in ("STP", "STP LMT", *TRAIL_TYPES)
            and o.get("status") not in ("PendingCancel", *DEAD_ORDER_STATES)
        ]
        if not mine:
            return None
        side = 1 if action == "SELL" else -1
        trails = [o for o in mine if is_trail(o)]
        keep = (
            trails[0] if trails else max(mine, key=lambda o: side * float(o.get("auxPrice") or 0))
        )
        for o in mine:
            if o is not keep:
                await self.cancel(o.get("orderId"))
                self.log(f"[{symbol}] cancelled duplicate exit order {o.get('orderId')}")
        return keep

    # --- news ---

    async def news_feed(
        self, since: int = 0, symbols: list[str] | None = None, limit: int = 200
    ) -> dict | None:
        """The backend's news feed after item ``since``; naming ``symbols`` keeps their headlines collected.
        None when it can't be read."""
        data = await self.get(
            "/news/feed",
            params={"since": since, "symbols": ",".join(symbols or []), "limit": limit},
        )
        return data.get("data") if data and data.get("success") else None

    async def share_sales(self, symbol: str, since: datetime) -> list[dict] | None:
        """The company's SEC filings after ``since`` by which it sells shares or registers them for sale
        (``form``, ``time`` in New York), newest first. None = not known, which is not the same as none."""
        data = await self.get(f"/news/share-sales/{symbol}", params={"since": since.isoformat()})
        return data["data"]["filings"] if data and data.get("success") else None

    async def news_headlines(
        self, symbol: str, provider_codes: str = "", total_results: int = 20
    ) -> list[dict]:
        """Historical headlines for a symbol, newest first (empty on failure)."""
        data = await self.get(
            f"/news/headlines/{symbol}",
            params={"provider_codes": provider_codes, "total_results": total_results},
        )
        if not data or not data.get("success"):
            return []
        return data.get("data", [])

    async def news_tones(self, headlines: list[str]) -> list[float] | None:
        """FinBERT's score of each headline, -1 bad .. +1 good; None where the backend can't give it."""
        data = await self.post("/news/tone", {"headlines": headlines})
        if not data or not data.get("success"):
            return None
        return data["data"]["tones"]

    async def news_second_look(self, **question) -> tuple[bool, str]:
        """(buy, why) from Claude for a headline (POST /news/second-look). Anything but a clear buy is a no."""
        data = await self.post("/news/second-look", question)
        if not data or not data.get("success"):
            return False, "no verdict: the backend didn't answer"
        return bool(data["data"]["buy"]), str(data["data"]["why"])

    # --- orders ---

    async def place_limit(
        self, symbol: str, action: str, shares: int, limit_price: float, **flags
    ) -> dict | None:
        """Marketable limit; ``flags`` passes session fields like outside_rth/
        tif/exchange. Returns the order result dict (orderId/filled/...) or None."""
        resp = await self.post(
            "/orders/limit",
            {
                "symbol": symbol,
                "action": action,
                "quantity": shares,
                "limit_price": limit_price,
                "wait_fill": True,
                **flags,
            },
        )
        return resp.get("data") if resp and resp.get("success") else None

    async def place_on_close(
        self,
        symbol: str,
        action: str,
        shares: int,
        limit_price: float | None = None,
        oca_group: str | None = None,
        oca_type: int | None = None,
    ) -> dict | None:
        """A market-on-close (or with ``limit_price`` limit-on-close) order: fills in the closing
        auction at the official close. ``oca_group`` joins the position's protective stop so the
        first to fill cancels the other; IB takes it only in a non-blocking group (type 3, the
        backend's default), so that stop must have been placed with ``oca_type`` 3. Returns the
        order result dict, None if refused."""
        body: dict = {"symbol": symbol, "action": action, "quantity": shares}
        if limit_price is not None:
            body["limit_price"] = limit_price
        if oca_group:
            body["oca_group"] = oca_group
            if oca_type:
                body["oca_type"] = oca_type
        resp = await self.post("/orders/on-close", body)
        return resp.get("data") if resp and resp.get("success") else None

    @order_work
    async def fill_limit(
        self, symbol: str, action: str, shares: int, limit_price: float, **flags
    ) -> dict | None:
        """Marketable limit that never leaves a resting orphan: whatever didn't
        fill in the wait window is cancelled, and ``filled``/``avgFillPrice``
        are the *final* numbers, re-read after the cancel so shares that filled
        while it was in flight are counted. Same dict shape as ``place_limit``;
        None if the request failed."""
        result = await self.place_limit(symbol, action, shares, limit_price, **flags)
        if result is None:
            return None
        filled = int(result.get("filled") or 0)
        if filled < shares:
            filled, avg = await self._cancel_remainder(
                result.get("orderId"), filled, result.get("avgFillPrice")
            )
            result = {**result, "filled": filled, "avgFillPrice": avg}
        self._record_fill(symbol, action, filled)
        return result

    async def _cancel_remainder(
        self, order_id: int | None, filled: int, avg_fill_price: float | None
    ) -> tuple[int, float | None]:
        """Cancel an order's unfilled remainder, then re-read it: more shares
        can fill between the fill report and the cancel landing. Returns the
        final ``(filled, avgFillPrice)``."""
        if order_id is None:
            return filled, avg_fill_price
        await self.cancel(order_id)
        # The fill is final only once IB has ended the order: a read right after the cancel was
        # sent missed shares filled on the way, held then with no stop and in no ledger.
        deadline = clock.monotonic() + CANCEL_CONFIRM_SECONDS
        while True:
            final = await self.order(order_id)
            ended = final is not None and final.get("status") in ORDER_DONE_STATES
            if ended or clock.monotonic() >= deadline:
                break
            await asyncio.sleep(CANCEL_POLL_SECONDS)
        if not ended:
            self.log(f"order {order_id}: cancel not confirmed, counting the fills reported so far")
        if final:
            final_filled = int(final.get("filled") or 0)
            if final_filled > filled:
                filled = final_filled
                avg_fill_price = final.get("avgFillPrice") or avg_fill_price
        return filled, avg_fill_price

    async def place_stop(
        self,
        symbol: str,
        shares: int,
        stop_price: float,
        action: str = "SELL",
        tif: str | None = None,
        limit_price: float | None = None,
        outside_rth: bool = False,
    ) -> int | None:
        """Protective stop (SELL for a long, BUY for a short); returns the
        orderId or None. ``tif`` "GTC" keeps it across days (default DAY);
        ``limit_price`` makes it a stop-limit, the only stop IB works in
        extended hours (with ``outside_rth``)."""
        payload = {"symbol": symbol, "action": action, "quantity": shares, "stop_price": stop_price}
        if tif:
            payload["tif"] = tif
        if limit_price is not None:
            payload["limit_price"] = limit_price
        if outside_rth:
            payload["outside_rth"] = True
        resp = await self.post("/orders/stop", payload)
        return resp["data"].get("orderId") if resp and resp.get("success") else None

    async def place_trailing(
        self,
        symbol: str,
        shares: int,
        trailing_pct: float,
        stop_price: float | None = None,
        action: str = "SELL",
    ) -> int | None:
        """Trailing stop (SELL for a long, BUY for a short); returns the
        orderId or None.

        ``stop_price`` sets the initial trailStopPrice — a floor the stop starts
        at and only ratchets up from. Used to lock in a minimum profit (the
        trail never falls back below this level)."""
        payload = {
            "symbol": symbol,
            "action": action,
            "quantity": shares,
            "trailing_percent": trailing_pct,
        }
        if stop_price is not None:
            payload["stop_price"] = stop_price
        resp = await self.post("/orders/trailing-stop", payload)
        return resp["data"].get("orderId") if resp and resp.get("success") else None

    async def order(self, order_id: int) -> dict | None:
        """One order's status/fill progress, or None when unknown/unreachable."""
        data = await self.get(f"/orders/{order_id}")
        return data.get("data") if data and data.get("success") else None

    async def buy_with_stop(
        self,
        symbol: str,
        shares: int,
        limit_price: float,
        stop_price: float,
        exits: dict | None = None,
    ) -> dict | None:
        """``enter_with_stop`` for a long."""
        return await self.enter_with_stop(symbol, "BUY", shares, limit_price, stop_price, exits)

    @order_work
    async def enter_with_stop(
        self,
        symbol: str,
        action: str,
        shares: int,
        limit_price: float,
        stop_price: float,
        exits: dict | None = None,
        overnight: bool = False,
    ) -> dict | None:
        """Marketable limit (BUY to go long, SELL to go short) with an attached
        protective stop on the other side (one IB bracket), so the stop is live
        at the broker the instant the entry fills instead of an HTTP round-trip
        later.

        ``exits`` adds broker-managed exit fields to the bracket (``oca_type``
        and the ``stop_adjust_*`` adjustable-stop fields of
        ``POST /orders/bracket``). They are only kept on a clean, full fill
        with a working stop; on a partial fill or a dead stop a plain stop
        protects the shares and ``native`` comes back False so the caller
        manages exits itself. On a native fill ``stopOcaGroup`` is the stop's
        OCA group as TWS named it (it renames bracket groups), for joining
        more exit orders to it; None if TWS hasn't reported one.

        ``overnight``: the stop is GTC, for a position held past today (a DAY stop
        ends with the day). It then outlives the position too, unless whoever
        ends the position cancels it, as ``close_symbol`` does.

        Returns ``{"orderId", "filled", "avgFillPrice", "status",
        "stopOrderId", "takeProfitOrderId", "native", "stopOcaGroup"}``
        (``filled == 0`` means no position and nothing left working), or None
        if the request failed.
        Keeps the cancel-then-place convention: there is never more than one
        live stop on a position.
        """
        exit_action = "SELL" if action == "BUY" else "BUY"
        tif = "GTC" if overnight else None
        resp = await self.post(
            "/orders/bracket",
            {
                "symbol": symbol,
                "action": action,
                "quantity": shares,
                "limit_price": limit_price,
                "stop_loss_price": stop_price,
                "wait_fill": True,
                **({"exit_tif": tif} if tif else {}),
                **(exits or {}),
            },
        )
        if not resp or not resp.get("success"):
            return None
        parent, stop = resp["data"]["parent"], resp["data"]["stopLoss"]
        order_id, stop_id = parent.get("orderId"), stop.get("orderId")
        tp_id = (resp["data"].get("takeProfit") or {}).get("orderId")
        native = bool(exits)
        filled = int(parent.get("filled") or 0)

        if filled < shares:
            # Broker-managed exits are sized for the full order: drop them.
            await self.cancel(tp_id)
            tp_id, native = None, False
            # Never leave a resting orphan: cancel the unfilled remainder (with
            # nothing filled IB cancels the attached stop along with it), then
            # re-read in case more shares filled before the cancel landed.
            filled, avg = await self._cancel_remainder(order_id, filled, parent.get("avgFillPrice"))
            parent = {**parent, "avgFillPrice": avg}
            # The attached stop is sized for the full order; firing that many
            # off a partial fill would flip the position. Replace it with one
            # for exactly the filled shares (or drop it when nothing filled).
            await self.cancel(stop_id)
            stop_id = (
                await self.place_stop(symbol, filled, stop_price, exit_action, tif)
                if filled
                else None
            )
        else:
            status = (await self.order(stop_id) or {}).get("status") if stop_id else None
            if stop_id is None or status in DEAD_ORDER_STATES:
                # Only replace a stop known to be dead: if its status is merely
                # unknown, a second stop could double-sell.
                self.log(
                    f"[{symbol}] attached stop not working ({status}); placing standalone stop"
                )
                # The take-profit's OCA partner is gone; a lone take-profit
                # next to a full-size standalone stop could over-sell.
                await self.cancel(tp_id)
                tp_id, native = None, False
                stop_id = await self.place_stop(symbol, filled, stop_price, exit_action, tif)

        native = native and filled > 0
        self._record_fill(symbol, action, filled)
        return {
            "orderId": order_id,
            "filled": filled,
            "avgFillPrice": float(parent.get("avgFillPrice") or 0.0),
            "status": parent.get("status"),
            "stopOrderId": stop_id,
            "takeProfitOrderId": tp_id,
            "native": native,
            "stopOcaGroup": await self._oca_group(stop_id) if native else None,
        }

    async def _oca_group(self, order_id: int | None, attempts: int = 6) -> str | None:
        """An order's OCA group as TWS reports it. TWS echoes (and may rename)
        the group asynchronously after placement, so poll briefly."""
        for i in range(attempts):
            group = (await self.order(order_id) or {}).get("ocaGroup") if order_id else None
            if group and not str(group).startswith("bracket-"):
                return group  # TWS's own name
            if i < attempts - 1:
                await asyncio.sleep(0.5)
        return group or None  # TWS kept our name (or reported none)

    async def protect(
        self,
        symbol: str,
        shares: int,
        level: float,
        action: str = "SELL",
        **stop_kwargs: Any,
    ) -> str | None:
        """Make sure this client's own ``action`` stops cover ``shares`` of ``symbol``: count the
        shares its stops / trails still working (not being cancelled) have left to fill, and place a
        stop at ``level`` for the rest (``stop_kwargs`` go to ``place_stop``: tif, limit_price,
        outside_rth). A part-filled stop covers only its remainder. Returns what covers it, or None
        when nothing does: open orders unreadable (a stop cancelled moments ago may still work, and
        a second next to it could over-close) or no stop could be placed for the shortfall. For a
        process about to exit (``runtime.flatten_until_flat``)."""
        listed = await self.open_orders()
        if listed is None:
            return None
        ref = self.headers.get("X-Order-Ref")
        working, covered = [], 0.0
        for o in listed:
            if (
                o.get("symbol") == symbol
                and str(o.get("action", "")).upper() == action
                and o.get("orderRef") == ref
                and str(o.get("orderType", "")).upper() in ("STP", "STP LMT", *TRAIL_TYPES)
                and o.get("status") not in ("PendingCancel", "Cancelled", "ApiCancelled")
            ):
                left = float(o.get("remaining") or 0) or max(
                    float(o.get("quantity") or 0) - float(o.get("filled") or 0), 0.0
                )
                if left > 0:
                    working.append(f"{o.get('orderType')} {o.get('orderId')} ({left:g})")
                    covered += left
        short = int(shares - covered)
        if short < 1:
            return ("existing " + ", ".join(working)) if working else None
        if level <= 0:
            return None
        order_id = await self.place_stop(symbol, short, level, action, **stop_kwargs)
        if order_id is None:
            return None
        placed = f"stop {order_id} @ {level:.2f}"
        if working:
            return f"existing {', '.join(working)} + {placed} for {short}"
        return placed

    async def cancel(self, order_id: int | None) -> None:
        """Ask for a cancel, again while the backend can't take it: most callers have done with the
        order then, and one whose cancel got lost would work on with nobody knowing it (the rest of
        an entry, a sell beside a new stop)."""
        if order_id is None:
            return
        path, deadline = f"/orders/cancel/{order_id}", clock.monotonic() + CANCEL_SEND_SECONDS
        while True:
            again = True
            try:
                r = await self._send_post(path)
                # else refused (another client's order): no use. 409: it was resent to a backend
                # that has restarted since; asking for a cancel twice does no harm
                again = r.status_code >= 500 or r.status_code == 409
                r.raise_for_status()
                return
            except Exception as e:
                if not again or clock.monotonic() >= deadline:
                    self.log(f"POST {path} failed: {describe(e)}")
                    return
            await asyncio.sleep(CANCEL_SEND_PAUSE)

    async def stop_failed(self, symbol: str, side: int, level: float, price: float) -> bool:
        """True once ``price`` (the last seen) and the live quote have been STOP_FAIL_PCT past the stop
        at ``level`` for STOP_FAIL_SECONDS with the position still held: the broker's stop isn't
        going to fire, so the caller closes. IB held RUBI's for a share locate on 2026-12-22 and
        it never triggered, 2.89 -> 1.25. ``side`` +1 long, -1 short. No request while the price
        is on the right side of the stop."""

        def past(p: float | None) -> bool:
            return bool(p and level > 0 and side * (p - level) < -STOP_FAIL_PCT * level)

        if not past(price):
            self._past_stop.pop(symbol, None)
            return False
        since = self._past_stop.setdefault(symbol, clock.monotonic())
        if clock.monotonic() - since < STOP_FAIL_SECONDS or not await self.market_data_live():
            return False
        quote = await self.quote(symbol) or {}
        if not past(quote.get("bid" if side > 0 else "ask")):
            return False
        self._past_stop.pop(symbol, None)
        self.log(
            f"[{symbol}] stop error: price {price:.2f} is past the stop @ {level:.2f} and it hasn't "
            "fired; closing the position"
        )
        return True

    async def cancel_confirmed(
        self, order_id: int | None, symbol: str = "", held: float = 0.0
    ) -> str:
        """Cancel ``order_id`` and wait for IB to say how it ended, before anything replaces it.

        "done": it no longer works and filled nothing, so a replacement can't trade beside it.
        "filled": it filled (all or part) before the cancel landed: the position changed, so a
        replacement sized for it would over-close (a break-even stop placed after the old stop
        filled opens the reverse position). "unknown": not confirmed within CANCEL_CONFIRM_SECONDS:
        treat it as still working. An order the backend can't look up (placed before a backend
        restart) and no longer lists counts as "done" only while the account still holds
        ``held`` shares (signed) of ``symbol``: a stop that filled would have changed that."""
        if order_id is None:
            return "done"
        await self.cancel(order_id)
        deadline = clock.monotonic() + CANCEL_CONFIRM_SECONDS
        while True:
            order = await self.order(order_id)
            if order is not None:
                if order.get("status") in ORDER_DONE_STATES:
                    return "filled" if float(order.get("filled") or 0) > 0 else "done"
            elif symbol and held:
                listed = await self.open_orders()
                if listed is not None and all(o.get("orderId") != order_id for o in listed):
                    positions = await self.positions_or_none()
                    now = float(((positions or {}).get(symbol) or {}).get("position") or 0)
                    return "done" if positions is not None and now == held else "unknown"
            if clock.monotonic() >= deadline:
                return "unknown"
            await asyncio.sleep(CANCEL_POLL_SECONDS)

    # --- options ---

    async def call(
        self, method: str, path: str, payload: dict | None = None
    ) -> tuple[dict | None, str | None]:
        """``(data, error)`` of one backend call. Unlike ``get`` / ``post`` the
        backend's reason comes back instead of being logged: an options
        preview is refused for ordinary reasons (budget below one unit, no
        two-sided quote) that the caller decides how to report."""
        try:
            r = await self.http.request(method, path, json=payload, headers=self.headers)
        except Exception as e:
            return None, f"backend unreachable: {e}"
        try:
            body = r.json()
        except ValueError:
            body = None
        if r.status_code >= 400 or not isinstance(body, dict) or not body.get("success"):
            detail = body.get("detail") if isinstance(body, dict) else None
            return None, str(detail or f"HTTP {r.status_code}")
        return body.get("data"), None

    async def option_regime(self, symbol: str) -> tuple[dict | None, str | None]:
        """Trend / volatility regime and the strategy it calls for."""
        return await self.call("GET", f"/options/regime/{symbol}")

    async def option_chain(
        self, symbol: str, expiry: str | None = None
    ) -> tuple[dict | None, str | None]:
        """Listed expirations and strikes (``expiry``: that expiration's own strikes)."""
        path = f"/options/chain/{symbol}" + (f"?expiry={expiry}" if expiry else "")
        return await self.call("GET", path)

    async def option_preview(
        self, symbol: str, strategy: str, **params
    ) -> tuple[dict | None, str | None]:
        """Build and price a catalog strategy (``max_risk`` / ``quantity`` /
        ``dte``); nothing is ordered."""
        body = {"symbol": symbol, "strategy": strategy} | {
            k: v for k, v in params.items() if v is not None
        }
        return await self.call("POST", "/options/strategy/preview", body)

    async def option_price_legs(
        self, symbol: str, legs: list[dict], quantity: int
    ) -> tuple[dict | None, str | None]:
        """Current prices and risk of explicit legs."""
        body = {"symbol": symbol, "legs": legs, "quantity": quantity}
        return await self.call("POST", "/options/order/preview", body)

    async def option_order(
        self, symbol: str, legs: list[dict], quantity: int, limit_price: float, tif: str = "DAY"
    ) -> tuple[dict | None, str | None]:
        """One order for the legs (a combo for 2+). ``limit_price`` is the
        signed net premium per share: + debit paid, - credit received."""
        body = {
            "symbol": symbol,
            "legs": legs,
            "quantity": quantity,
            "limit_price": limit_price,
            "tif": tif,
        }
        return await self.call("POST", "/options/order", body)

    async def option_positions(self) -> list[dict] | None:
        """Option positions at the broker; None (not []) when unreachable."""
        data, _ = await self.call("GET", "/options/positions")
        return data

    async def close_option(self, con_id: int) -> tuple[dict | None, str | None]:
        """Close one option contract's position at the touch."""
        return await self.call("POST", f"/options/positions/close/{con_id}")

    async def order_status(self, order_id: int) -> dict | None:
        """``order`` without the failure log: an order from before a backend
        restart is unknown, which the caller handles."""
        data, _ = await self.call("GET", f"/orders/{order_id}")
        return data

    # --- position exits ---

    async def close_symbol(self, symbol: str, shares: int | None = None) -> bool:
        """Close the stock position in ``symbol``; True once the close is sent. ``shares`` (signed:
        + long, - short) = at most those, what an algo holds itself; without it the account's
        whole position, shares bought by hand included.

        A 404 means the backend's positions hold none, usually because a stop or the algo's
        own exit flattened it a moment earlier (top trade rate's session-end flattens: ABNB
        2026-11-27, SPCX 12-01). It is logged without the word "failed", which error alerts
        count, and still returns False: the caller decides from its next positions read, since
        an empty position list is not proof enough to forget a position."""
        path = f"/positions/close/{symbol}"
        self.close_order.pop(symbol, None)  # first: gap would count the last close's fills again
        try:
            r = await self._send_post(path, None if shares is None else {"shares": shares})
        except Exception as e:
            self.log(f"POST {path} failed: {describe(e)}")
            return False
        self._flat_on_close.discard(symbol)
        if r.status_code == 404:
            self._flat_on_close.add(symbol)
            self.log(f"close {symbol}: the account holds no {symbol} position (already flat?)")
            return False
        try:
            r.raise_for_status()
            resp = r.json()
        except Exception as e:
            self.log(f"POST {path} failed: {describe(e)}")
            return False
        if not resp or not resp.get("success"):
            return False
        data = resp.get("data") or {}
        if data.get("orderId") is not None:
            self.close_order[symbol] = data["orderId"]
        if shares is not None and data.get("status") in ("Filled", "AlreadyFlat"):
            # It owns none now. Left to the next positions read, the ledger would shrink to what the
            # account still holds: shares bought by hand, which the algo's next run then adopted.
            self.cap_owned(symbol, 0)
        return True

    async def exited(self, symbol: str, shares: int, *order_ids: int | None) -> bool:
        """One of these exit orders of this algo (a stop, a trail, an on-close order, an earlier
        close) already closed all its ``shares`` (unsigned) of ``symbol``. Asked before a close: while the account
        also holds shares bought by hand its position doesn't go flat with the algo's, and the
        close would sell those. The ledger then says it owns none.

        Only a finished order counts: a stop for 10 that has sold 6 is still working for the 4 left,
        and its 6 say nothing about those 4."""
        for order_id in order_ids:
            if order_id is None:
                continue
            order = await self.order(order_id)
            if (
                order
                and order.get("status") == "Filled"
                and float(order.get("filled") or 0) >= shares
            ):
                self.log(
                    f"[{symbol}] order {order_id} already closed all {shares}: nothing to close"
                )
                self.cap_owned(symbol, 0)
                return True
        return False

    def close_found_flat(self, symbol: str) -> bool:
        """The last ``close_symbol`` of ``symbol`` was refused because the account held none."""
        return symbol in self._flat_on_close

    def close_outcome(self, symbol: str) -> str:
        """How a False from ``close_symbol`` reads in a log line: an error only if it was one."""
        return "found no position (already flat?)" if self.close_found_flat(symbol) else "failed"

    # Deliberately no close_all(): several algos share one account, so an
    # algo must only ever close the symbols it owns.
