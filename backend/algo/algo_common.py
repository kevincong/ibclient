"""Shared plumbing for the standalone trading algos.

Every algo is an HTTP client of the always-running FastAPI backend — none of
them opens its own IBKR connection (the backend holds the single IB session).
This module collects what they all share:

  * ``BackendClient`` — thin async wrapper over the backend's REST API with
    the error handling every algo repeated (log-and-return-None on failure).
  * ``make_logger`` — console + per-run file logging via ``run_logger``.
  * ``ema`` / ``rsi`` — the indicator math used by the signals.
  * ``now_ny`` / ``NY`` — US-Eastern clock; ``session`` / ``is_rth`` /
    ``order_flags`` — the session calendar (holidays, early closes) shared
    with the backend via ``app.core.market_calendar``.

Strategy logic, session gating, and position management stay in each algo —
only mechanics live here.
"""

import asyncio
import contextlib
import json
import os
import signal
import sys
from collections.abc import Callable

import httpx

import run_logger

# The session calendar is pure Python shared with the backend (no IB import).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.core import clock
from app.core.market_calendar import NY, close_shifted, is_rth, now_ny, session, session_end

__all__ = [
    "BACKEND_URL",
    "NY",
    "OVERNIGHT_VENUE",
    "BackendClient",
    "close_shifted",
    "ema",
    "is_rth",
    "make_logger",
    "now_ny",
    "order_flags",
    "rsi",
    "run_algo",
    "session",
    "session_end",
]


BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8000")

DATA_LIVE_CACHE_SECONDS = 5.0
# A fresh fill may not show in /positions/ yet: don't shrink or drop its
# ownership record for this long.
OWNED_SETTLE_SECONDS = 60.0


def _price_levels(rows: list[dict], best_first_key, levels: int) -> list[float]:
    """Sizes of the best ``levels`` prices, merging rows at the same price:
    SMART depth lists a price once per exchange."""
    sizes: dict[float, float] = {}
    for row in rows:
        sizes[row["price"]] = sizes.get(row["price"], 0.0) + row["size"]
    return [sizes[p] for p in sorted(sizes, key=best_first_key)[:levels]]


def book_imbalance(
    bids: list[dict], asks: list[dict], levels: int = 5, decay: float = 0.6
) -> float | None:
    """Depth-weighted book imbalance in [-1, 1], positive when bids outweigh
    asks: (B - A) / (B + A), with level i weighted ``decay ** i`` so the touch
    dominates (Cont/Kukanov/Stoikov). None for an empty, one-sided or crossed
    book, which says nothing about pressure."""
    if not bids or not asks:
        return None
    if max(b["price"] for b in bids) >= min(a["price"] for a in asks):
        return None
    bid_depth = sum(
        size * decay**i for i, size in enumerate(_price_levels(bids, lambda p: -p, levels))
    )
    ask_depth = sum(
        size * decay**i for i, size in enumerate(_price_levels(asks, lambda p: p, levels))
    )
    total = bid_depth + ask_depth
    return (bid_depth - ask_depth) / total if total > 0 else None


class OwnershipLedger:
    """Shares an algo opened, per symbol (signed: + long, - short), persisted
    in ``logs/<owner>.owned.json`` across runs.

    Several algos and manual orders (dashboard, Claude app via MCP) share one
    account, so on restart an algo must adopt only what it opened itself — a
    position placed by hand must never get an algo's stops, profit-taking or
    end-of-day flatten. Updated from the algo's own fills; shrunk to what the
    broker actually holds on every positions read (stops/take-profits that
    filled at the broker, closes), so it never claims manual shares.
    """

    def __init__(self, owner: str, log_dir: str | None = None) -> None:
        self.path = os.path.join(log_dir or run_logger.LOG_DIR, f"{owner}.owned.json")
        self._data: dict[str, dict] = self._load()

    def _load(self) -> dict[str, dict]:
        try:
            with open(self.path) as f:
                data = json.load(f)
            return {s: e for s, e in data.items() if isinstance(e, dict) and e.get("shares")}
        except OSError, ValueError:
            return {}

    def _save(self) -> None:
        run_logger.write_atomic(self.path, json.dumps(self._data, indent=1, sort_keys=True))

    def shares(self, symbol: str) -> float:
        return float(self._data.get(symbol, {}).get("shares") or 0.0)

    def snapshot(self) -> dict[str, float]:
        return {s: self.shares(s) for s in self._data}

    def add(self, symbol: str, delta: float) -> None:
        """Record this algo's fill: + bought, - sold."""
        new = self.shares(symbol) + delta
        if abs(new) < 1e-9:
            self._data.pop(symbol, None)
        else:
            self._data[symbol] = {"shares": new, "updated": clock.time()}
        self._save()

    def sync(self, positions: dict[str, dict]) -> None:
        """Shrink to the broker's actual holdings: drop symbols that are flat
        (or flipped), cap the rest. Never grows — manual shares added to the
        same symbol stay unowned."""
        changed = False
        now = clock.time()
        for symbol, entry in list(self._data.items()):
            if now - float(entry.get("updated") or 0) < OWNED_SETTLE_SECONDS:
                continue
            held = float((positions.get(symbol) or {}).get("position") or 0)
            owned = float(entry["shares"])
            if held == 0 or (held > 0) != (owned > 0):
                del self._data[symbol]
                changed = True
            elif abs(held) < abs(owned):
                entry["shares"] = held
                changed = True
        if changed:
            self._save()

    def owned(self, positions: dict[str, dict]) -> dict[str, dict]:
        """The broker positions this algo owns, capped at its own shares."""
        result = {}
        for symbol in self._data:
            pos = positions.get(symbol)
            held = float((pos or {}).get("position") or 0)
            owned = self.shares(symbol)
            if pos and held and (held > 0) == (owned > 0):
                capped = min(abs(held), abs(owned)) * (1 if held > 0 else -1)
                result[symbol] = {**pos, "position": capped}
        return result


# IBKR's overnight session venue (20:00-04:00 ET); requires overnight permission.
OVERNIGHT_VENUE = "OVERNIGHT"


def order_flags(session_name: str) -> dict:
    """Limit-order routing fields for a session: RTH plain SMART; extended
    hours SMART with outside_rth; overnight routed to the OVERNIGHT venue."""
    if session_name == "RTH":
        return {"outside_rth": False, "tif": "DAY", "exchange": "SMART"}
    if session_name == "EXT":
        return {"outside_rth": True, "tif": "DAY", "exchange": "SMART"}
    return {"outside_rth": True, "tif": "DAY", "exchange": OVERNIGHT_VENUE}


# Process signals an algo understands (sent by the backend's /algos endpoints
# or by hand with `kill`):
#   SIGINT / Ctrl+C, SIGTERM -> stop; positions keep their broker stops and a
#                               later run adopts them
#   SIGUSR1                  -> close this algo's own positions, then stop
FLATTEN_SIGNAL = signal.SIGUSR1


def run_algo(algo, log: Callable[[str], None]) -> None:
    """Shared ``main()`` for the algos: run ``algo.run()`` until stopped.

    On FLATTEN_SIGNAL the run loop is cancelled, then ``algo.flatten_owned()``
    closes only the positions this algo holds (never close-all: other algos
    share the account), then the process exits. ``algo.close()`` always runs.
    """

    async def runner() -> None:
        loop = asyncio.get_running_loop()
        flatten = asyncio.Event()
        task = asyncio.create_task(algo.run())
        loop.add_signal_handler(FLATTEN_SIGNAL, flatten.set)
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        waiter = asyncio.create_task(flatten.wait())
        try:
            done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if waiter in done:
                log("flatten requested: stopping and closing this algo's positions")
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                await algo.flatten_owned()
                log("flatten finished; stopping")
            elif not task.cancelled():
                task.result()  # surface a crash
            else:
                log("stopping (terminated)")
        finally:
            waiter.cancel()
            await algo.close()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        log("stopping (keyboard interrupt)")


def make_logger(name: str, time_fmt: str = "%H:%M:%S") -> Callable[[str], None]:
    """Logger that prints and appends to this run's ``backend/algo/logs`` file."""

    def log(msg: str) -> None:
        line = f"[{now_ny().strftime(time_fmt)}] {msg}"
        print(line, flush=True)
        run_logger.write_line(name, line)

    return log


def ema(values: list[float], period: int) -> float:
    k = 2 / (period + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def rsi(values: list[float], period: int) -> float:
    """Wilder's RSI over the close series. Returns 50 (neutral) if too short."""
    if len(values) <= period:
        return 50.0
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    seed = deltas[:period]
    avg_gain = sum(d for d in seed if d > 0) / period
    avg_loss = sum(-d for d in seed if d < 0) / period
    for d in deltas[period:]:
        gain = d if d > 0 else 0.0
        loss = -d if d < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


# IB order states that mean "no longer working and never will be".
DEAD_ORDER_STATES = frozenset({"Cancelled", "ApiCancelled", "Inactive"})


def _is_stock(row: dict) -> bool:
    """Backend position / order rows carry ``secType``; rows without one
    (older backends) are stock."""
    return row.get("secType", "STK") == "STK"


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
        self.log = log
        self._data_live, self._data_checked_at = True, float("-inf")
        self.ledger = OwnershipLedger(owner) if owner and ledger else None
        self._last_positions: dict[str, dict] = {}
        # Sent with every request (not baked into the client), so the tag
        # survives anything that swaps self.http.
        self.headers = {"X-Order-Ref": f"algo:{owner}"} if owner else {}
        self.http = httpx.AsyncClient(base_url=base_url, timeout=30.0)

    async def aclose(self) -> None:
        await self.http.aclose()

    # --- raw verbs ---

    async def get(self, path: str, params: dict | None = None, quiet: bool = False) -> dict | None:
        """``quiet``: the caller polls fast and reports failures itself."""
        try:
            r = await self.http.get(path, params=params, headers=self.headers)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if not quiet:
                self.log(f"GET {path} failed: {e}")
            return None

    async def post(self, path: str, payload: dict | None = None) -> dict | None:
        try:
            r = await self.http.post(path, json=payload, headers=self.headers)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            self.log(f"POST {path} failed: {e}")
            return None

    # --- market data ---

    async def quote(self, symbol: str) -> dict | None:
        """Live bid/ask/last/spread_pct; None when the endpoint fails."""
        data = await self.get(f"/market/quote/{symbol}")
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

    async def contract_info(self, symbol: str) -> dict | None:
        """Static contract facts (stockType, industry, category); None on failure."""
        data = await self.get(f"/market/contract/{symbol}")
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

    async def executions(self) -> list[dict] | None:
        """Today's stock fills with commissions; None (not []) when
        unreachable so callers can tell "no fills" from "couldn't ask".
        Option fills are left out: they share the underlying's symbol and
        would be matched to the algo's stock trades."""
        data = await self.get("/orders/executions")
        if not data or not data.get("success"):
            return None
        return [e for e in data.get("data", []) if _is_stock(e)]

    async def history(self, symbol: str, bar_size: str, duration: str, use_rth: bool) -> list[dict]:
        data = await self.get(
            f"/market/history/{symbol}",
            params={
                "bar_size": bar_size,
                "duration": duration,
                "use_rth": "true" if use_rth else "false",
            },
        )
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
        """``positions_or_none`` that keeps the last good snapshot through a
        failed read. Algos treat a missing symbol as closed and cancel its
        stops, so a backend blip must not look like every position going flat."""
        positions = await self.positions_or_none()
        if positions is None:
            self.log("positions read failed; using the last good snapshot")
            return self._last_positions
        return positions

    async def owned_positions(self) -> dict[str, dict]:
        """Only the positions this algo opened (capped at its own shares) —
        what it may adopt on restart. Without an owner: all positions."""
        positions = await self.positions()
        return self.ledger.owned(positions) if self.ledger is not None else positions

    def _record_fill(self, symbol: str, action: str, filled: float) -> None:
        if self.ledger is not None and filled:
            self.ledger.add(symbol, filled if action == "BUY" else -filled)

    async def open_orders(self) -> list[dict]:
        """Open stock orders. Option / combo orders share the underlying's
        symbol, so they're left out: an algo reconciling "its" symbol's
        orders must never cancel or count an options order."""
        data = await self.get("/orders/open")
        if not data or not data.get("success"):
            return []
        return [o for o in data.get("data", []) if _is_stock(o)]

    # --- news ---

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
        final = await self.order(order_id)
        if final:
            final_filled = int(final.get("filled") or 0)
            if final_filled > filled:
                filled = final_filled
                avg_fill_price = final.get("avgFillPrice") or avg_fill_price
        return filled, avg_fill_price

    async def place_stop(
        self, symbol: str, shares: int, stop_price: float, action: str = "SELL"
    ) -> int | None:
        """Protective stop (SELL for a long, BUY for a short); returns the
        orderId or None."""
        resp = await self.post(
            "/orders/stop",
            {
                "symbol": symbol,
                "action": action,
                "quantity": shares,
                "stop_price": stop_price,
            },
        )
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

    async def enter_with_stop(
        self,
        symbol: str,
        action: str,
        shares: int,
        limit_price: float,
        stop_price: float,
        exits: dict | None = None,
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

        Returns ``{"orderId", "filled", "avgFillPrice", "status",
        "stopOrderId", "takeProfitOrderId", "native", "stopOcaGroup"}``
        (``filled == 0`` means no position and nothing left working), or None
        if the request failed.
        Keeps the cancel-then-place convention: there is never more than one
        live stop on a position.
        """
        exit_action = "SELL" if action == "BUY" else "BUY"
        resp = await self.post(
            "/orders/bracket",
            {
                "symbol": symbol,
                "action": action,
                "quantity": shares,
                "limit_price": limit_price,
                "stop_loss_price": stop_price,
                "wait_fill": True,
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
                await self.place_stop(symbol, filled, stop_price, exit_action) if filled else None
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
                stop_id = await self.place_stop(symbol, filled, stop_price, exit_action)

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

    async def cancel(self, order_id: int | None) -> None:
        if order_id is None:
            return
        await self.post(f"/orders/cancel/{order_id}")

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

    async def option_chain(self, symbol: str) -> tuple[dict | None, str | None]:
        """Listed expirations and strikes."""
        return await self.call("GET", f"/options/chain/{symbol}")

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

    async def close_symbol(self, symbol: str) -> bool:
        resp = await self.post(f"/positions/close/{symbol}")
        return bool(resp and resp.get("success"))

    # Deliberately no close_all(): several algos share one account, so an
    # algo must only ever close the symbols it owns.
