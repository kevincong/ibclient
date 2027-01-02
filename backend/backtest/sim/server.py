"""The simulated backend: the REST surface the algos use, answered in-process.

``SimHTTP`` stands in for ``BackendClient.http`` (an ``httpx.AsyncClient``),
so every ``BackendClient`` method — and with it the algo — runs unchanged.
Request bodies are validated with the backend's own pydantic models and the
responses have the backend's shapes. News headlines come from the archive
(``backtest/sources/news.py``: ``fetch --news``), each one ``sim.news_delay`` after its
stamp. SSR state (``/market/ssr``) is ``execq.SsrBook`` on the simulation's bars at sim time: the
previous sessions and today's completed minutes; only ``restricted`` (and ``day``) carry values. Company
figures, short interest and earnings dates are those known before the simulated day. Share-sale filings
(``/news/share-sales``) come from ``share_sales.json`` in the data folder, ``{symbol: [[time, form], ...]}`` with
times that carry an offset; without the file nothing is known (404). Not
simulated: article bodies, options, order flow and RVOL (404).
"""

import asyncio
import json
import random
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
from pydantic import ValidationError

from app.core import allocator, clock
from app.core.errors import AppError
from app.core.market import trade_flow
from app.core.market_calendar import NY, session, sessions_before
from app.core.orders.price_ticks import round_to_tick
from app.models.order_models import (
    BracketOrderRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    OnCloseOrderRequest,
    StopOrderRequest,
    TrailingStopOrderRequest,
)
from app.services.company.earnings_service import earnings_service
from app.services.company.fundamentals_service import fundamentals_service
from app.services.company.short_interest_service import short_interest_service
from backtest.recordings.scans import TOP_TRADE_RATE_MAX_AGE, ScanNotRecorded, SimScans
from backtest.sim.broker import Order, SimBroker
from backtest.sim.synth import MarketSim
from backtest.sources.news import SimNews

WAIT_FILL_TIMEOUT = 20.0  # as app.services.orders.order_service
WAIT_FILL_POLL = 0.25
EXT_HOURS_SLIPPAGE_PCT = 0.003  # close orders outside RTH: marketable limit past the touch


class SimResponse:
    def __init__(self, status_code: int, body: dict) -> None:
        self.status_code, self._body = status_code, body

    def json(self) -> dict:
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self._body.get('detail')}")


class ApiError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        self.status, self.detail = status, detail


class SimHTTP:
    """The slice of ``httpx.AsyncClient`` that ``BackendClient`` uses."""

    def __init__(self, backend: SimBackend) -> None:
        self.backend = backend

    async def request(self, method, path, params=None, json=None, headers=None) -> SimResponse:
        if trouble := self.backend.trouble(path):
            if trouble == "unreachable":
                raise httpx.ConnectError("simulated: the backend can't be reached")
            return SimResponse(503, {"success": False, "detail": "simulated: no answer from TWS"})
        try:
            data = await self.backend.handle(method.upper(), path, params or {}, json, headers)
            if path == "/health":
                # The real /health is the one answer without the envelope (app/api/health.py):
                # wrapped, the algos read no "mode" (top trade rate then applied its live-only
                # daily loss limit in every backtest) and found market_data only by a fallback.
                return SimResponse(200, data)
            return SimResponse(200, {"success": True, "data": data})
        except ApiError as e:
            return SimResponse(e.status, {"success": False, "detail": e.detail})

    async def get(self, path, params=None, headers=None) -> SimResponse:
        return await self.request("GET", path, params=params, headers=headers)

    async def post(self, path, json=None, headers=None, timeout=None) -> SimResponse:
        return await self.request("POST", path, json=json, headers=headers)

    async def aclose(self) -> None:
        pass


def _flag(value, default: bool) -> bool:
    if value is None:
        return default
    return value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes")


class SimBackend:
    sizing = allocator.Settings()  # the allocator's, as shipped

    def __init__(
        self,
        market: MarketSim,
        broker: SimBroker,
        news: SimNews | None = None,
        scans: SimScans | None = None,
    ) -> None:
        self.market, self.broker = market, broker
        self.news = news or SimNews(delay=market.params.news_delay)
        self.scans = scans or SimScans()
        self.requests = 0
        self.finbert = None
        self.failed = 0  # requests that got no answer (``sim.fail``)
        self._trouble = random.Random(f"{market.params.seed}:trouble")
        self._burst: dict[str, int] = {}  # kind of request -> how many more of it fail
        self._ssr_book = None
        self._sales: dict[str, list] | None = None
        # Top-trade-rate lists served: from the recording (of which empty for a
        # gap in it, and names listed / with bars), or the day's fixed names.
        self.screener = {"recorded": 0, "gaps": 0, "listed": 0, "priced": 0, "fixed": 0}

    def _screener(self, name: str, now: float, limit: int) -> list[str]:
        """The recorded top-trade-rate list of that minute when the day has one
        (names without bars left out: nothing can be simulated on them), else
        the stand-in of :meth:`MarketSim.scanner`."""
        if name == "top-trade-rate":
            listed = self.scans.recent("TOP_TRADE_RATE", now, TOP_TRADE_RATE_MAX_AGE)
            if listed is not None:
                listed = listed[:limit]
                priced = [s for s in listed if self.market.series(s, now) is not None]
                self.screener["recorded"] += 1
                self.screener["gaps"] += not listed
                self.screener["listed"] += len(listed)
                self.screener["priced"] += len(priced)
                return priced
            self.screener["fixed"] += 1
        return self.market.scanner(now, limit)

    def _tones(self, headlines: list[str]) -> list[float]:
        """FinBERT as the backend serves it, in this process (and blocking: simulated time stands still)."""
        if self.finbert is None:
            try:
                from app.core.company.finbert import FinBert

                self.finbert = FinBert()
            except Exception as e:
                raise ApiError(503, f"FinBERT unavailable: {e}") from e
        return self.finbert.score(headlines)

    def client(self) -> SimHTTP:
        return SimHTTP(self)

    def trouble(self, path: str) -> str | None:
        """``sim.fail``: what goes wrong with this request, before the backend does anything. The
        next few of its kind often fail too, as they do while TWS or the backend restarts."""
        if not (share := self.market.params.fail):
            return None
        kind = "/".join("id" if p.isdigit() else p for p in path.split("/")[1:3])
        if left := self._burst.get(kind, 0):
            self._burst[kind] = left - 1
        elif self._trouble.random() < share:
            self._burst[kind] = self._trouble.choice((0, 0, 1, 2, 5))
        else:
            return None
        self.failed += 1
        return "unreachable" if self._trouble.random() < 0.3 else "refused"

    async def handle(self, method: str, path: str, params: dict, body, headers) -> object:
        self.requests += 1
        now = clock.time()
        ref = (headers or {}).get("X-Order-Ref")
        parts = [p for p in path.split("/") if p]
        head, tail = (parts[0] if parts else ""), parts[1:]

        if method == "GET":
            if path == "/health":
                return {
                    "status": "healthy",
                    "mode": self.market.params.mode,
                    "market_data": {"live": True},
                }
            if head == "market" and len(tail) == 2:
                return self._market(tail[0], tail[1].upper(), params, now)
            if head == "watchlist" and tail in (["top-trade-rate"], ["most-active"]):
                symbols = self._screener(tail[0], now, int(params.get("limit", 20)))
                return {"name": tail[0], "symbols": symbols}
            if head == "watchlist" and tail[:1] == ["scan"] and len(tail) == 2:
                try:
                    symbols = self.scans.scan(tail[1], now, int(params.get("limit", 20)))
                except ScanNotRecorded as e:
                    raise ApiError(404, str(e)) from None
                return {"name": tail[1], "location": "recorded", "filters": {}, "symbols": symbols}
            if path == "/positions/":
                return self.broker.position_rows(now)
            if path == "/orders/open":
                return self.broker.open_orders(now)
            if path == "/orders/executions":
                return self.broker.executions_today(now)
            if head == "orders" and len(tail) == 1 and tail[0].isdigit():
                self.broker.advance(now)
                order = self.broker.orders.get(int(tail[0]))
                if order is None:
                    raise ApiError(404, f"Order {tail[0]} not found")
                return self.broker.info(order)
            if head == "allocator" and tail[:1] == ["size"] and len(tail) == 2:
                return self._size(tail[1], now)
            if head == "fundamentals" and len(tail) == 1:
                return self._company(fundamentals_service.get, tail[0], params, now, "quarters")
            if head == "short-interest" and len(tail) == 1:
                return self._company(short_interest_service.get, tail[0], params, now, "periods")
            if head == "earnings" and len(tail) == 1:
                return self._company(earnings_service.next, tail[0], params, now)
            if head == "news" and tail[:1] == ["share-sales"] and len(tail) == 2:
                return self._share_sales(tail[1].upper(), params["since"], now)
            if head == "news" and tail[:1] == ["headlines"] and len(tail) == 2:
                return self.news.headlines(
                    tail[1],
                    now,
                    total=int(params.get("total_results") or 20),
                    providers=params.get("provider_codes") or "",
                    start=params.get("start") or "",
                )
        elif method == "POST":
            if path == "/news/tone":
                return {"success": True, "data": {"tones": self._tones(body["headlines"])}}
            if path == "/news/second-look":
                why = "no model calls in a backtest"
                return {"success": True, "data": {"buy": False, "why": why}}
            if head == "orders" and tail and tail[0] == "cancel" and len(tail) == 2:
                order_id = int(tail[1])
                done = self.broker.cancel(order_id, now)
                return {"orderId": order_id, "cancelled": done}
            if path == "/orders/cancel-all":
                return {"requested": True, "openOrdersBefore": self.broker.cancel_all(now)}
            if head == "orders" and len(tail) == 1:
                return await self._order(tail[0], body or {}, ref)
            if head == "positions" and tail[:1] == ["close"] and len(tail) == 2:
                return await self._close(tail[1].upper(), ref, (body or {}).get("shares"))
        raise ApiError(404, f"{method} {path} is not simulated")

    # --- market data ---

    def _market(self, what: str, symbol: str, params: dict, now: float) -> object:
        if what == "quote":
            quote = self.market.quote(symbol, now)
            if quote:
                bid, ask, last = quote
                return {
                    "symbol": symbol,
                    "bid": bid,
                    "ask": ask,
                    "last": last,
                    "spread_pct": (ask - bid) / ((ask + bid) / 2),
                    "data_type": "live",
                    "live": True,
                }
            last = self.market.last_price(symbol, now)
            if last is None:
                raise ApiError(503, f"No market data for {symbol}")
            # Between sessions: no book, only the last bar's close.
            return {
                "symbol": symbol,
                "bid": None,
                "ask": None,
                "last": last,
                "spread_pct": None,
                "data_type": "none",
                "live": False,
            }
        if what == "price":
            price = self.market.last_price(symbol, now)
            if price is None:
                raise ApiError(503, f"No market data for {symbol}")
            return {"symbol": symbol, "price": price}
        if what == "depth":
            book = self.market.book(symbol, now, int(params.get("num_rows", 5)))
            if book is None:
                raise ApiError(503, f"No market depth for {symbol}")
            bids, asks = book
            return {
                "symbol": symbol,
                "bids": [{"price": p, "size": float(s)} for p, s in bids],
                "asks": [{"price": p, "size": float(s)} for p, s in asks],
            }
        if what == "contract":
            return self.market.store.contract(symbol)
        if what == "ssr":
            return self._ssr(symbol, now)
        if what == "rvol":
            return self._rvol(symbol, _flag(params.get("use_rth"), True), now)
        if what == "history":
            return self.market.history(
                symbol,
                params.get("bar_size", "5 mins"),
                params.get("duration", "2 D"),
                _flag(params.get("use_rth"), False),
                now,
            )
        raise ApiError(404, f"/market/{what} is not simulated")

    def _company(self, ask, symbol: str, params: dict, now: float, count: str = "") -> dict:
        """What was known before the simulated day, whatever ``as_of`` asks: never a later one."""
        day = datetime.fromtimestamp(now, NY).date().isoformat()
        more = {count: int(params[count])} if count in params else {}
        try:
            return ask(symbol.upper(), min(params.get("as_of") or day, day), **more)
        except AppError as e:
            raise ApiError(e.status_code, str(e)) from None

    def _share_sales(self, symbol: str, since: str, now: float) -> dict:
        if self._sales is None:
            file = Path(self.market.store.root) / "share_sales.json"
            self._sales = json.loads(file.read_text()) if file.exists() else {}
        if symbol not in self._sales:
            raise ApiError(404, f"{symbol}: no share-sale filings in this data folder")
        after = datetime.fromisoformat(since)
        after = after if after.tzinfo else after.replace(tzinfo=NY)
        filed = sorted(
            ((datetime.fromisoformat(t), f) for t, f in self._sales[symbol]), reverse=True
        )
        known = [
            {"form": form, "time": when.astimezone(NY).isoformat()}
            for when, form in filed
            if when > after and when.timestamp() <= now
        ]
        return {"symbol": symbol, "since": after.isoformat(), "filings": known}

    def _size(self, key: str, now: float) -> dict:
        """The allocator as shipped (``sizing``): its state from the data folder's VIX and VIX3M days, where it
        sizes by it. No risk weights: they need months of results."""
        closes = [
            {b["date"][:10]: b["close"] for b in self.market.history(s, "1 day", "1 M", True, now)}
            for s in ("VIX", "VIX3M")
        ]
        day = datetime.fromtimestamp(now, NY).date()
        state = allocator.classify(*closes, sessions_before(day, allocator.RATIO_DAYS))
        size = allocator.size(key, self.sizing, state, {})
        return {"size": size, "why": f"market {state or 'state unknown'}"}

    def _rvol(self, symbol: str, use_rth: bool, now: float) -> dict:
        """Today's volume to now against the same time on the earlier days of a week, as live."""
        bars = self.market.history(symbol, "1 min", "1 W", use_rth, now)
        seen = [
            SimpleNamespace(date=datetime.fromisoformat(str(b["date"])), volume=b["volume"])
            for b in bars
        ]
        got = trade_flow.relative_volume(seen)
        if got is None:
            raise ApiError(503, f"No volume to compare for {symbol}")
        return {"symbol": symbol, **got}

    def _ssr(self, symbol: str, now: float) -> dict:
        """The live route's shape (``market_service.get_ssr``); the rest of its fields are null here."""
        if self._ssr_book is None:
            from backtest.performance.execq import (
                SsrBook,
            )  # lazy: execq pulls in the scorecard / fee modules

            self._ssr_book = SsrBook.of([self.market.store])
        return {
            "symbol": symbol,
            "day": datetime.fromtimestamp(now, NY).date().isoformat(),
            "restricted": self._ssr_book.restricted(symbol, now),
            "carried_over": None,
            "triggered_today": None,
            "prev_close": None,
            "trigger_price": None,
            "today_low": None,
        }

    # --- orders ---

    async def _order(self, kind: str, body: dict, ref: str | None) -> dict:
        models = {
            "limit": LimitOrderRequest,
            "stop": StopOrderRequest,
            "trailing-stop": TrailingStopOrderRequest,
            "bracket": BracketOrderRequest,
            "market": MarketOrderRequest,
            "on-close": OnCloseOrderRequest,
        }
        if kind not in models:
            raise ApiError(404, f"POST /orders/{kind} is not simulated")
        try:
            req = models[kind].model_validate(body)
        except ValidationError as e:
            raise ApiError(422, "; ".join(err["msg"] for err in e.errors())) from None
        await asyncio.sleep(self.broker.params.latency)  # the order's trip to the exchange
        now = clock.time()
        base = {"symbol": req.symbol, "action": req.action, "quantity": req.quantity, "ref": ref}
        place = self.broker.place

        if kind == "market":
            return self._result(place(now, type="MKT", **base), orderType="MARKET")
        if kind == "on-close":
            limit = round_to_tick(req.limit_price) if req.limit_price is not None else None
            order = place(
                now,
                type="LOC" if limit is not None else "MOC",
                limit=limit,
                oca_group=req.oca_group,
                oca_type=(req.oca_type or 3) if req.oca_group else None,  # as the backend
                **base,
            )
            extra = {"limitPrice": limit} if limit is not None else {}
            return self._result(
                order,
                orderType="LIMIT_ON_CLOSE" if limit is not None else "MARKET_ON_CLOSE",
                **extra,
            )
        if kind == "limit":
            limit = round_to_tick(req.limit_price)
            order = place(
                now,
                type="LMT",
                limit=limit,
                tif=req.tif,
                outside_rth=req.outside_rth,
                exchange=req.exchange,
                oca_group=req.oca_group,
                oca_type=(req.oca_type or 1) if req.oca_group else None,
                **base,
            )
            if req.wait_fill:
                await self._wait(order)
            return self._result(
                order,
                orderType="LIMIT",
                limitPrice=limit,
                filled=order.filled,
                avgFillPrice=round(order.avg, 4),
            )
        if kind == "stop":
            stop = round_to_tick(req.stop_price)
            order = place(
                now, type="STP", stop=stop, tif=req.tif, outside_rth=req.outside_rth, **base
            )
            return self._result(order, orderType="STOP", stopPrice=stop, tif=req.tif)
        if kind == "trailing-stop":
            stop = round_to_tick(req.stop_price) if req.stop_price is not None else None
            order = place(
                now,
                type="TRAIL",
                trail_pct=req.trailing_percent,
                stop=stop,
                tif=req.tif,
                outside_rth=req.outside_rth,
                **base,
            )
            return self._result(
                order,
                orderType="TRAILING_STOP",
                trailingPercent=req.trailing_percent,
                trailStopPrice=stop,
                tif=req.tif,
            )
        return await self._bracket(req, base, now)

    async def _bracket(self, req: BracketOrderRequest, base: dict, now: float) -> dict:
        legs = {"tif": req.tif, "outside_rth": req.outside_rth}
        limit = round_to_tick(req.limit_price)
        parent = self.broker.place(now, type="LMT", limit=limit, **legs, **base)
        # TWS renames a bracket's OCA group once an explicit type is set (the
        # algos join more exits to the group under TWS's name).
        group = f"TWS{parent.id}" if req.oca_type else f"bracket-{parent.id}"
        exit_base = base | {"action": "SELL" if req.action == "BUY" else "BUY"}
        exit_legs = legs | {"tif": req.exit_tif or req.tif}
        child = {
            "parent_id": parent.id,
            "oca_group": group,
            "oca_type": req.oca_type or 1,
            # Live at once if the entry already filled on arrival.
            "active": parent.filled > 0,
        }
        take_profit = None
        if req.take_profit_price is not None:
            take_profit = self.broker.place(
                now,
                type="LMT",
                limit=round_to_tick(req.take_profit_price),
                **exit_legs,
                **child,
                **exit_base,
            )
        adjust = None
        if req.stop_adjust_trigger_price is not None:
            adjust = {
                "trigger": round_to_tick(req.stop_adjust_trigger_price),
                "stop": round_to_tick(req.stop_adjust_stop_price),
                "trail": round_to_tick(req.stop_adjust_trailing_amount)
                if req.stop_adjust_trailing_amount is not None
                else None,
            }
        stop_price = round_to_tick(req.stop_loss_price)
        stop = self.broker.place(
            now, type="STP", stop=stop_price, adjust=adjust, **exit_legs, **child, **exit_base
        )
        if req.wait_fill:
            await self._wait(parent)
        return {
            "symbol": req.symbol,
            "action": req.action,
            "quantity": req.quantity,
            "parent": self._result(
                parent,
                orderType="LIMIT",
                limitPrice=limit,
                filled=parent.filled,
                avgFillPrice=round(parent.avg, 4),
            ),
            "takeProfit": self._result(take_profit, orderType="LIMIT", limitPrice=take_profit.limit)
            if take_profit
            else None,
            "stopLoss": self._result(stop, orderType="STOP", stopPrice=stop_price),
        }

    async def _wait(self, order: Order) -> None:
        deadline = clock.time() + WAIT_FILL_TIMEOUT
        while order.working and clock.time() < deadline:
            await asyncio.sleep(WAIT_FILL_POLL)
            self.broker.advance(clock.time())

    @staticmethod
    def _result(order: Order, **extra) -> dict:
        return {
            "orderId": order.id,
            "symbol": order.symbol,
            "action": order.action,
            "quantity": order.quantity,
            "status": order.status,
            **extra,
        }

    async def _close(self, symbol: str, ref: str | None, shares: int | None = None) -> dict:
        """POST /positions/close: cancel the resting exits, then a market
        order in RTH, else a marketable limit off the touch. ``shares`` (signed): at most those."""
        broker = self.broker
        broker.advance(clock.time())
        if symbol not in broker.positions or (
            shares is not None and (shares > 0) != (broker.positions[symbol].qty > 0)
        ):
            raise ApiError(404, f"No stock position found for symbol: {symbol}")
        exit_action = "SELL" if broker.positions[symbol].qty > 0 else "BUY"
        cancelled = []
        for order in list(broker.live.values()):
            if order.symbol == symbol and order.action == exit_action:
                broker.cancel(order.id, clock.time())
                cancelled.append(order.id)
        await asyncio.sleep(broker.params.latency)
        now = clock.time()
        broker.advance(now)
        pos = broker.positions.get(symbol)
        if pos is None:
            return {
                "orderId": None,
                "symbol": symbol,
                "quantity": 0,
                "status": "AlreadyFlat",
                "cancelledOrders": cancelled,
            }
        quantity = abs(pos.qty) if shares is None else min(abs(pos.qty), abs(shares))
        base = {"symbol": symbol, "action": exit_action, "quantity": quantity, "ref": ref}
        name = session(datetime.fromtimestamp(now, NY))
        if name == "RTH":
            order, order_type, limit = broker.place(now, type="MKT", **base), "MARKET", None
        else:
            quote = self.market.quote(symbol, now)
            touch = quote[0 if exit_action == "SELL" else 1] if quote else None
            touch = touch or self.market.last_price(symbol, now)
            if not touch:
                raise ApiError(503, f"No quote to price the closing order for {symbol}")
            sell = exit_action == "SELL"
            factor = 1 - EXT_HOURS_SLIPPAGE_PCT if sell else 1 + EXT_HOURS_SLIPPAGE_PCT
            limit = round_to_tick(touch * factor, "down" if sell else "up")
            order = broker.place(
                now,
                type="LMT",
                limit=limit,
                outside_rth=True,
                exchange="OVERNIGHT" if name == "OVERNIGHT" else "SMART",
                **base,
            )
            order_type = "LIMIT"
        return self._result(
            order,
            orderType=order_type,
            limitPrice=limit,
            cancelledOrders=cancelled,
            fractionalRemainder=None,
        )
