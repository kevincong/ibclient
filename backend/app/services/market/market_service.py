import asyncio
import logging
import time
from datetime import UTC, datetime

from app.core.errors import (
    BadRequestError,
    MarketDataError,
    NotFoundError,
    UpstreamTimeoutError,
)
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection, ib_request
from app.core.ib.ib_numbers import bar_time, has, num
from app.core.ib.market_data import market_data, market_depth
from app.core.ib.polling import poll_until
from app.core.ib.tick_stream import tick_streams
from app.core.market import ssr as ssr_rule
from app.core.market.order_book import book_imbalance, microprice
from app.core.market.trade_flow import Quote, Trade, flow_stats, relative_volume
from app.core.market_calendar import NY, RTH_OPEN, now_ny
from app.core.orders.order_tags import ORDER_REF

log = logging.getLogger(__name__)

# Snapshot fields arrive asynchronously after a subscription starts; poll and
# return as soon as the data lands (instant on a warm subscription, typically
# a few hundred ms on a cold one), with this as the ceiling.
SNAPSHOT_TIMEOUT = 1.5
# The same for tick 236 (shortable shares); unanswered, is_shortable assumes shortable.
SHORTABLE_TIMEOUT = 0.5
# A new depth subscription fills in bursts: about 10 rows per side at once, the
# rest up to about 3 s later. How long after subscribing a book may still grow.
DEPTH_FILL_SECONDS = 3.5
HISTORY_TIMEOUT = 30.0
# IB market data types: the type IB actually sent on a stream (ticker.marketDataType). The backend
# asks for 4 (ib_connection.connect), and IB still sends 1 (live) wherever the account has a live
# subscription and the market trades; 2-4 are its fallbacks.
DATA_TYPES = {1: "live", 2: "frozen", 3: "delayed", 4: "delayed-frozen"}
# Order flow comes from IB historical ticks: one request returns at most 1000
# ticks (about 15 s of trades on a name like NVDA mid-session). Results are
# cached briefly so polling algos don't trip IB's historical-data pacing.
FLOW_MAX_TICKS = 1000
FLOW_CACHE_SECONDS = 5.0
RVOL_CACHE_SECONDS = 60.0
# A quote with no last price and no book (market closed, data not live) falls
# back to the latest 1-min bar close. Dashboard and algos poll quotes every few
# seconds, and IB refuses identical history requests within 15 s (pacing,
# error 162), so the fallback is cached per contract, a "no bars" answer too.
LAST_CLOSE_CACHE_SECONDS = 60.0
# The SSR state reads daily bars; an algo may ask before each short entry.
SSR_CACHE_SECONDS = 60.0


def valid_price(value) -> bool:
    """Reject None, NaN (nan != nan), and non-positive prices."""
    return value is not None and value == value and value > 0


def _first_valid(*values):
    return next((float(v) for v in values if valid_price(v)), None)


def _ib_end(end: str | None) -> str:
    """IB ``endDateTime`` (UTC ``yyyymmdd-HH:MM:SS``) for an ISO date or
    datetime; "" (now) for None. Naive values are New York time and a bare
    date means the end of that day."""
    if not end:
        return ""
    try:
        when = datetime.fromisoformat(end)
    except ValueError:
        raise BadRequestError(f"end must be an ISO date or datetime, got {end!r}") from None
    if len(end) <= 10:
        when = when.replace(hour=23, minute=59, second=59)
    if when.tzinfo is None:
        when = when.replace(tzinfo=NY)
    return when.astimezone(UTC).strftime("%Y%m%d-%H:%M:%S")


def _ticker_price(ticker):
    """The last trade when it lies inside the spread (or there is no two-sided quote), else
    the mid (ib_async's ``marketPrice``); else the last trade. Not IB's ``close`` tick:
    between sessions that can be a session older than the latest trade (a Sunday TSLA read
    Thursday's close, 8% off Friday's), so callers fall back to the latest 1-min bar
    (extended hours included) and only then to ``close``."""
    return _first_valid(ticker.marketPrice(), ticker.last)


class MarketService:
    def __init__(self) -> None:
        # Contract details don't change intraday: one IB round-trip per symbol.
        self._info_cache: dict[str, dict] = {}
        self._flow_cache: dict[tuple, tuple[float, dict]] = {}
        self._rvol_cache: dict[tuple, tuple[float, dict]] = {}
        self._ssr_cache: dict[str, tuple[float, dict]] = {}
        self._last_close: dict[object, tuple[float, asyncio.Future]] = {}

    async def get_order_flow(self, symbol: str, seconds: float = 60.0, anchor: str = "now") -> dict:
        """Who is initiating trades: buy- vs sell-initiated volume over the
        last ``seconds`` (Lee-Ready, from IB historical TRADES + BID_ASK ticks;
        late/unreported prints excluded). ``span_s`` is how much of the window
        the last FLOW_MAX_TICKS trades actually cover. ``anchor="last"`` ends
        the window at the latest trade instead of now (for closed markets)."""
        key = (symbol, seconds, anchor)
        cached = self._flow_cache.get(key)
        if cached and time.monotonic() - cached[0] < FLOW_CACHE_SECONDS:
            return cached[1]
        contract = await contracts.stock(symbol)
        ib = ib_connection.history_ib()
        now = datetime.now(UTC)

        def ticks(what: str):
            return ib_request(
                ib.reqHistoricalTicksAsync(contract, "", now, FLOW_MAX_TICKS, what, useRth=False),
                f"{what.lower()} ticks for {symbol}",
            )

        raw_trades, raw_quotes = await asyncio.gather(ticks("TRADES"), ticks("BID_ASK"))
        trades = [
            Trade(t.time, t.price, t.size)
            for t in raw_trades or []
            if t.price > 0 and t.size > 0 and not t.tickAttribLast.unreported
        ]
        quotes = [Quote(q.time, q.priceBid, q.priceAsk) for q in raw_quotes or []]
        last = max((t.time for t in trades), default=None)
        end = last if anchor == "last" and last else now
        result = {
            "symbol": symbol,
            "window_s": seconds,
            **flow_stats(trades, quotes, end, seconds),
            "last_trade_age_s": round((now - last).total_seconds(), 1) if last else None,
        }
        self._flow_cache[key] = (time.monotonic(), result)
        return result

    async def get_relative_volume(self, symbol: str, use_rth: bool = True) -> dict:
        """Time-of-day relative volume: today's volume so far vs the average
        volume up to the same time over the prior sessions of the last week.
        ``use_rth=False`` includes pre-market/after-hours bars (e.g. a
        pre-market RVOL at 8:00 vs prior days' volume by 8:00)."""
        key = (symbol, use_rth)
        cached = self._rvol_cache.get(key)
        if cached and time.monotonic() - cached[0] < RVOL_CACHE_SECONDS:
            return cached[1]
        contract = await contracts.stock(symbol)
        ib = ib_connection.history_ib()
        bars = await ib_request(
            ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",
                durationStr="1 W",
                barSizeSetting="1 min",
                whatToShow="TRADES",
                useRTH=use_rth,
                formatDate=1,
                timeout=0,  # ib_request's ceiling: a timeout is a 504, not []
            ),
            f"relative volume history for {symbol}",
            timeout=HISTORY_TIMEOUT,
        )
        result = relative_volume(bars or [])
        if result is None:
            raise MarketDataError(f"Not enough intraday history for {symbol} relative volume")
        result = {"symbol": symbol, "use_rth": use_rth, **result}
        self._rvol_cache[key] = (time.monotonic(), result)
        return result

    async def get_ssr(self, symbol: str) -> dict:
        """SEC Rule 201 state of ``symbol`` (``app/core/market/ssr.py``) for ``day``: today on a trading
        day, else the next trading day (whose restriction can only come from the last session).
        From IB's regular-session daily bars: the previous two sessions, and today's bar so far
        once the regular session has opened (``today_low``). ``restricted`` is None (unknown) when
        those bars are missing, today's included after the open. ``triggered_today``: the
        restriction also covers the next trading day. Cached SSR_CACHE_SECONDS per symbol."""
        cached = self._ssr_cache.get(symbol)
        if cached and time.monotonic() - cached[0] < SSR_CACHE_SECONDS:
            return cached[1]
        now = now_ny()
        day = ssr_rule.next_trading_day(now.date())
        prev = ssr_rule.previous_trading_day(day)
        before = ssr_rule.previous_trading_day(prev)
        contract = await contracts.stock(symbol)
        bars = await self.get_contract_history(contract, "1 day", "10 D", True)
        by_day = {str(b["date"])[:10]: b for b in bars}
        p, b0 = by_day.get(prev.isoformat()), by_day.get(before.isoformat())
        opened = day == now.date() and now.time() >= RTH_OPEN
        today = by_day.get(day.isoformat()) if opened else None
        prev_low, prev_close = (p["low"], p["close"]) if p else (None, None)
        today_low = today["low"] if today else None
        state = ssr_rule.restricted(prev_low, b0["close"] if b0 else None, prev_close, today_low)
        carried = None if state is None else ssr_rule.triggered(prev_low, b0["close"])
        triggered_today = (
            None
            if prev_close is None or (opened and today is None)
            else today_low is not None and ssr_rule.triggered(today_low, prev_close)
        )
        if state is False and triggered_today is None:
            state = None  # open, but today's bar is missing: a trigger today can't be ruled out
        result = {
            "symbol": symbol,
            "day": day.isoformat(),
            "restricted": state,
            "carried_over": carried,
            "triggered_today": triggered_today,
            "prev_close": prev_close,
            # 0.9 x a close in cents prints float noise (12.94 -> 11.645999999999999): 4 dp holds it
            # exactly; the rule itself compares the unrounded value
            "trigger_price": None
            if prev_close is None
            else round(ssr_rule.trigger_price(prev_close), 4),
            "today_low": today_low,
        }
        self._ssr_cache[symbol] = (time.monotonic(), result)
        return result

    async def get_contract_info(self, symbol: str) -> dict:
        """Static facts about a stock: its type (``COMMON``, ``ETF``, ``ADR``,
        ...), industry classification, and listing. Lets algos skip ETFs and
        avoid stacking positions in one industry."""
        cached = self._info_cache.get(symbol)
        if cached is not None:
            return cached
        contract = await contracts.stock(symbol)
        ib = ib_connection.get_ib()
        details = await ib_request(
            ib.reqContractDetailsAsync(contract), f"contract details for {symbol}"
        )
        if not details:
            raise MarketDataError(f"No contract details for {symbol}")
        d = details[0]
        info = {
            "symbol": symbol,
            "conId": contract.conId,
            "longName": d.longName,
            "stockType": d.stockType or None,
            "industry": d.industry or None,
            "category": d.category or None,
            "subcategory": d.subcategory or None,
            "primaryExchange": d.contract.primaryExchange if d.contract else None,
        }
        self._info_cache[symbol] = info
        return info

    async def get_contract_price(self, contract) -> float:
        """The price streaming for a qualified contract (``_ticker_price``), whatever its data
        type (live, frozen or delayed). Without one it raises, carrying IB's close tick as
        ``error.close``."""
        async with market_data.ticker(contract) as ticker:
            await poll_until(lambda: _ticker_price(ticker) is not None, SNAPSHOT_TIMEOUT)
            price = _ticker_price(ticker)
            close = _first_valid(ticker.close)
        if price is None:
            err = MarketDataError(f"Could not get price for {contract.symbol}")
            err.close = close
            raise err
        return price

    async def get_price(self, symbol: str) -> float:
        """Current market price for a symbol.

        The streaming price (live where subscribed, else IB's delayed or frozen fallback);
        without one (e.g. no quotes on the stream, between sessions or overnight), the most
        recent 1-min bar close, extended hours included; then IB's close tick.
        """
        return await self.get_contract_price_or_last(await contracts.stock(symbol))

    async def get_contract_price_or_last(self, contract) -> float:
        """The streaming price, else the latest 1-min bar close (weekends, overnight, a
        stream with no prices), else IB's close tick."""
        try:
            return await self.get_contract_price(contract)
        except MarketDataError as e:
            last = await self._last_bar_close(contract)
            if last is None:
                last = getattr(e, "close", None)
            if last is None:
                raise
            return last

    async def get_quote(self, symbol: str) -> dict:
        return await self.get_contract_quote(await contracts.stock(symbol))

    async def get_contract_quote(self, contract) -> dict:
        """Bid/ask/last snapshot for marketable-limit pricing, with the data type IB sent.

        Exposing the touch lets clients buy at the ask and sell at the bid
        instead of chasing a stale "last" (which tracks the wrong side of a
        wide book in thin sessions). Fields may be None when the venue isn't
        publishing that side. ``last`` is the last trade when inside the spread, else the mid
        (``_ticker_price``), then the most recent 1-min bar close, then IB's close tick, so
        the quote is never completely empty.
        """
        async with market_data.ticker(contract) as ticker:
            await poll_until(
                lambda: valid_price(ticker.bid) and valid_price(ticker.ask), SNAPSHOT_TIMEOUT
            )
            bid = _first_valid(ticker.bid)
            ask = _first_valid(ticker.ask)
            # the sizes at the touch (shares), only beside a price: the touch's lean predicts
            # the next tick (L1 imbalance / microprice, `app/core/market/order_book.py`)
            bid_size = num(getattr(ticker, "bidSize", None)) if bid is not None else None
            ask_size = num(getattr(ticker, "askSize", None)) if ask is not None else None
            last = _ticker_price(ticker)
            close = _first_valid(ticker.close)
            # marketDataType is None until IB reports the stream's type ("unknown",
            # not live), and IB may label an empty quote "delayed" between sessions:
            # with no prices the label says nothing, so report "none".
            has_prices = bid is not None or ask is not None or last is not None
            data_type = DATA_TYPES.get(ticker.marketDataType, "unknown") if has_prices else "none"
        # Live only with a real two-sided book from a type-1 stream.
        has_book = bid is not None and ask is not None
        live = data_type == "live" and has_book
        ib_connection.note_quote(contract.symbol, data_type, has_book)
        if last is None:
            if bid and ask:
                last = round((bid + ask) / 2, 4)
            else:
                last = await self._last_bar_close(contract)
                if last is None:
                    last = close  # IB's close tick: possibly a session old

        spread_pct = None
        if bid and ask and ask >= bid:
            spread_pct = (ask - bid) / ((ask + bid) / 2)

        return {
            "symbol": contract.symbol,
            "bid": bid,
            "ask": ask,
            "bid_size": bid_size,
            "ask_size": ask_size,
            "last": last,
            "spread_pct": spread_pct,
            # Algos must not price orders or run stops off non-live data
            # (e.g. delayed while the IBKR mobile app holds the live feed).
            "data_type": data_type,
            "live": live,
        }

    @staticmethod
    async def _wait_for_book(ticker, contract, num_rows: int) -> None:
        """Wait for rows on both sides, then, while the subscription is new,
        for all the rows asked for. A book that has had time to fill is used
        as it is, so polling a thin one stays instant."""
        await poll_until(lambda: bool(ticker.domBids and ticker.domAsks), SNAPSHOT_TIMEOUT)
        if ticker.domBids and ticker.domAsks:
            await poll_until(
                lambda: len(ticker.domBids) >= num_rows and len(ticker.domAsks) >= num_rows,
                max(0.0, DEPTH_FILL_SECONDS - market_depth.age(contract)),
            )

    async def get_ticks(self, symbol: str, since: int = 0, limit: int = 20_000) -> dict:
        """Tick-by-tick quotes (``q``: seq, ts, bid, ask, bid size, ask size) and
        trades (``t``: seq, ts, price, size, exchange, conditions, unreported,
        past limit) after ``since``. The first call starts the stream."""
        contract = await contracts.stock(symbol)
        return tick_streams.read(contract, since, limit)

    async def get_depth(self, symbol: str, num_rows: int = 5, smart_depth: bool = True) -> dict:
        """Level 2 order book snapshot: top ``num_rows`` price levels per side.

        ``smart_depth`` aggregates depth across exchanges into one book (IBKR
        SMART Depth); requires the account to have at least one market-depth
        subscription (e.g. NYSE ArcaBook or Nasdaq TotalView). The depth
        stream is shared and lingers briefly between polls, so an algo polling
        every 1-2s holds one depth line instead of re-subscribing each time
        (IBKR allows only a few concurrent depth subscriptions).
        """
        contract = await contracts.stock(symbol)
        async with market_depth.ticker(contract, num_rows, smart_depth) as ticker:
            market_depth.note_reader(contract, ORDER_REF.get())
            await self._wait_for_book(ticker, contract, num_rows)
            bids = [
                {"price": float(lvl.price), "size": float(lvl.size)}
                for lvl in list(ticker.domBids)[:num_rows]
                if valid_price(lvl.price)
            ]
            asks = [
                {"price": float(lvl.price), "size": float(lvl.size)}
                for lvl in list(ticker.domAsks)[:num_rows]
                if valid_price(lvl.price)
            ]

        if not bids and not asks:
            # Possibly rejected (e.g. error 309, all depth lines in use). A rejected
            # subscription never recovers and each poll would keep it alive, so
            # drop it: the next poll asks IB again.
            market_depth.drop_idle(contract)
            raise MarketDataError(
                f"No market depth for {symbol} — check that the account has a "
                "Level 2 depth subscription (e.g. NYSE ArcaBook / Nasdaq TotalView)"
            )
        age = market_depth.book_age(contract)
        # age_s: seconds since IB last changed a row of this book (a frozen feed keeps old rows)
        return {
            "symbol": symbol,
            "bids": bids,
            "asks": asks,
            "age_s": None if age is None else round(age, 2),
        }

    def depth_streaming(self) -> list[dict]:
        """The books already streaming (IBKR allows 3 at once), with who reads each:
        what the dashboard can show without taking a depth line."""
        out = []
        for book in market_depth.streaming():
            c = book["contract"]
            out.append(
                {
                    "symbol": c.symbol,
                    "conId": c.conId,
                    "rows": book["rows"],
                    "smart_depth": book["smart"],
                    "age_s": round(book["age_s"], 1),
                    "changed_s": None if book["changed_s"] is None else round(book["changed_s"], 1),
                    "readers": {r: round(age, 1) for r, age in sorted(book["readers"].items())},
                }
            )
        return sorted(out, key=lambda b: b["symbol"])

    async def peek_depth(self, symbol: str, num_rows: int = 10) -> dict:
        """The book of ``symbol`` if the backend already streams it, else 404. Never
        subscribes and never counts as a read, so it can't take one of IBKR's 3 depth
        lines or keep a book an algo has left from being given up."""
        contract = await contracts.stock(symbol)
        ticker = market_depth.peek(contract)
        if ticker is None:
            raise NotFoundError(
                f"No book streaming for {symbol}: the dashboard only shows the books an algo or "
                "the Book Recorder is reading (IBKR allows 3 at once)"
            )

        def side(levels) -> list[dict]:
            return [
                {
                    "price": float(lvl.price),
                    "size": float(lvl.size),
                    "exchange": lvl.marketMaker or "",
                }
                for lvl in list(levels)[:num_rows]
                if valid_price(lvl.price)
            ]

        bids, asks = side(ticker.domBids), side(ticker.domAsks)
        best_bid = max((b["price"] for b in bids), default=None)
        best_ask = min((a["price"] for a in asks), default=None)
        return {
            "symbol": symbol,
            "bids": bids,
            "asks": asks,
            "spread": None
            if best_bid is None or best_ask is None
            else round(best_ask - best_bid, 6),
            # top trade rate's and the Book Recorder's reading: 5 prices a side, level i x 0.6^i
            "imbalance": book_imbalance(bids, asks, 5, 0.6),
            "microprice": microprice(bids, asks),
            # Seconds since the subscription started (market_depth.age). Not get_depth's age_s,
            # which is seconds since IB last changed a row (book_age).
            "age_s": round(market_depth.age(contract), 1),
        }

    async def get_history(
        self,
        symbol: str,
        bar_size: str = "5 mins",
        duration: str = "2 D",
        use_rth: bool = False,
        end: str | None = None,
        adjusted: bool = False,
        index: str | None = None,
        quotes: bool = False,
    ) -> list:
        """Historical bars for a symbol, oldest first. ``end``: ISO date or
        datetime the bars end at (New York time unless it carries an offset;
        a bare date means the end of that day); default now.

        ``adjusted``: IB ``ADJUSTED_LAST`` bars, prices back-adjusted for
        dividends and splits, so a close-to-close change is the total return
        (TRADES bars leave dividends out: a T-bill ETF such as BIL looks flat).
        IB serves them only up to now, so they can't page back with ``end``.

        ``index``: the exchange of an index (IB secType IND, e.g. "CBOE" for
        VIX / VIX3M / VIX9D / SPX) instead of a stock; TRADES bars with no
        volume, so not ``adjusted``.

        ``quotes``: IB ``BID_ASK`` bars (open = average bid, close = average
        ask, low = lowest bid, high = highest ask; no volume)."""
        if quotes and (adjusted or index):
            raise BadRequestError("quotes bars are of a stock's own quotes: drop adjusted / index")
        if adjusted and end:
            raise BadRequestError("adjusted bars always end now: drop end, or drop adjusted")
        if index:
            if adjusted:
                raise BadRequestError("an index has no adjusted bars: drop adjusted")
            contract = await contracts.index(symbol, index.upper())
        else:
            contract = await contracts.stock(symbol)
        return await self.get_contract_history(
            contract,
            bar_size,
            duration,
            use_rth,
            what="ADJUSTED_LAST" if adjusted else "BID_ASK" if quotes else "TRADES",
            end=_ib_end(end),
        )

    async def get_contract_history(
        self,
        contract,
        bar_size: str,
        duration: str,
        use_rth: bool,
        what: str = "TRADES",
        end: str = "",
    ) -> list:
        """Bars for a qualified contract. ``what``: IB whatToShow, e.g. TRADES
        or OPTION_IMPLIED_VOLATILITY (the underlying's 30-day implied vol as
        an annualized decimal, one bar per period). Refused (503) at once while TWS has lost IB's
        servers (``history_ib``)."""
        ib = ib_connection.history_ib()
        # reqHistoricalDataAsync's own timeout returns [] (and cancels the request), which
        # reads as "no bars": e.g. backtest fetch then skipped a week. It is off; ib_request's
        # ceiling raises UpstreamTimeoutError (504) and its cancel makes ib_async cancel the
        # request at IB. IB's own "no data" answer (error 162) is still [].
        bars = await ib_request(
            ib.reqHistoricalDataAsync(
                contract,
                endDateTime=end,
                durationStr=duration,
                barSizeSetting=bar_size,
                whatToShow=what,
                useRTH=use_rth,
                formatDate=1,
                timeout=0,  # ib_request's ceiling: a timeout is a 504, not []
            ),
            f"historical data for {contract.symbol}",
            timeout=HISTORY_TIMEOUT,
        )
        return [
            {
                "date": str(bar_time(b.date)),
                "open": num(b.open),
                "high": num(b.high),
                "low": num(b.low),
                "close": num(b.close),
                # BID_ASK / MIDPOINT / IV bars carry no volume: 0, as ib_async 2 reported it
                "volume": num(b.volume) or 0.0,
            }
            for b in bars or []
        ]

    async def _last_bar_close(self, contract):
        """Most recent valid 1-min bar close (incl. extended hours), or None.
        Cached LAST_CLOSE_CACHE_SECONDS per contract; callers asking at the
        same time share one request. A failed request isn't cached."""
        key = getattr(contract, "conId", None) or contract.symbol
        cached = self._last_close.get(key)
        if cached and time.monotonic() - cached[0] < LAST_CLOSE_CACHE_SECONDS:
            pending = cached[1]
        else:
            pending = asyncio.ensure_future(self._read_last_bar_close(contract))
            self._last_close[key] = (time.monotonic(), pending)
        try:
            # Shielded: one caller giving up mustn't cancel the others' request.
            return await asyncio.shield(pending)
        except Exception:
            if self._last_close.get(key, (0.0, None))[1] is pending:
                del self._last_close[key]
            raise

    async def _read_last_bar_close(self, contract):
        if not ib_connection.server_connected:
            # TWS has lost IB's servers: the request could only time out (30 s) and its cancel draws
            # error 366. 12-10 00:15-07:35: 360 an hour from the Quote Recorder's 6 symbols alone.
            return None
        try:
            bars = await self.get_contract_history(contract, "1 min", "1 D", use_rth=False)
        except UpstreamTimeoutError as e:  # a fallback: the quote / price go on without it
            log.info("No bar close for %s: %s", contract.symbol, e)
            return None
        return next((float(b["close"]) for b in reversed(bars) if valid_price(b["close"])), None)

    async def is_shortable(self, contract) -> bool:
        """Whether a stock can be sold short, defaulting to True when unknown.

        Generic tick 236 reports shortable share counts; only an explicit
        "no shares available" answer counts as not shortable. Unknown is None (ib_async 3's
        unset value) or NaN (what market_data resets it to when a subscription starts).
        """
        try:
            async with market_data.ticker(contract) as ticker:
                await poll_until(lambda: has(ticker.shortableShares), SHORTABLE_TIMEOUT)
                shares = ticker.shortableShares
        except Exception:
            return True
        known = has(shares)
        return not (known and shares <= 0)


market_service = MarketService()
