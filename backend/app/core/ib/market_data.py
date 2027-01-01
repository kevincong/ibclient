"""Shared, reference-counted streaming market-data subscriptions.

Why this exists — two ib_async behaviours that bite snapshot-style callers:

1. ib_async keys tickers by conId and remembers only ONE reqId per
   (ticker, kind). Two overlapping ``reqMktData`` calls for the same contract
   overwrite each other's reqId, so the first ``cancelMktData`` kills the
   *second* caller's stream and the first stream is never cancelled — it
   leaks a market-data line until the session restarts (IBKR's default cap is
   100 lines; after that every request fails with error 101).
2. Tickers outlive their subscription. Re-requesting a symbol hands back the
   same Ticker still showing the previous snapshot's bid/ask, possibly hours
   old, so a "wait until bid and ask arrive" poll passes instantly on stale
   prices — and those prices are what marketable limits get priced off.

The pool keeps one subscription per (kind, conId), shared by every
concurrent caller, clears stale fields when a subscription starts, and keeps
it alive for a short linger after the last user so symbols the algos poll
every few seconds stay warm (instant quotes, far less request churn against
IBKR pacing limits).
"""

import asyncio
import logging
import math
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass

from ib_async import MarketDataStream, MarketDepthStream

from app.core.errors import MarketDataError
from app.core.ib.ib_connection import ib_connection

log = logging.getLogger(__name__)

# Default tick set plus 236 (shortable shares), so one subscription serves
# price, quote and shortability checks.
GENERIC_TICKS = "236"
MKT_LINGER = 30.0
# Option chains are snapshotted dozens of contracts at a time; release those
# lines quickly so a chain read doesn't hold IB's ~100-line market-data budget.
OPTION_LINGER = 5.0
DEPTH_LINGER = 10.0
# How long a caller wanting different params (route, depth rows) waits for
# in-flight readers of the current subscription before replacing it.
SWAP_WAIT = 3.0
# IBKR caps simultaneous market-data lines per account (100 by default) and
# every streaming quote counts: this backend's, each MCP server's, and TWS's
# own watchlists and charts. Stock and option quotes share this process's
# budget (depth has its own: IB's 3-request limit, below). At the budget an idle
# (lingering) line is released first, least recently used; if every line is
# in use the request waits up to LINE_WAIT for one, then fails with a 503
# instead of asking IB for line 101.
# The shares must add up: backend 50 + a few MCP servers at 10 leave room for
# TWS. They can't see each other's lines, so when IB still refuses one (error
# 101, and a TWS popup) this process stops at LINES_SPARE below what it held,
# for LINES_BACKOFF seconds (never under MIN_LINES), instead of asking again.
MAX_LINES = int(os.environ.get("IB_MAX_MKT_LINES", "50"))
LINE_WAIT = 5.0
LINES_SPARE = 5
LINES_BACKOFF = 900.0
MIN_LINES = 10
# IB allows 3 concurrent depth requests and rejects a 4th (error 309). Between
# polls every book is idle, so only one nobody has read for DEPTH_MIN_IDLE (more
# than the algos' 1-2 s polling gap) is given up for a new symbol: an abandoned
# book, not one in use. DEPTH_LINGER alone held an abandoned one for 10 s, during
# which the next symbol's polls were all rejected.
MAX_DEPTH_LINES = int(os.environ.get("IB_MAX_DEPTH_LINES", "3"))
DEPTH_MIN_IDLE = 3.0
# IB refused a depth line (error 309) while this process held fewer than 3: something else
# holds the rest. Stay at what is held for this long, then ask IB once more. 12-09: retried
# every ~2.5 s instead, 2,860 refused requests in 2.3 h.
DEPTH_BACKOFF = 60.0
# While IB keeps refusing (each re-probe refused again), the back-off doubles up to this; the first refusal of an
# episode logs a warning, the rest only at debug. 12-10: one warning a minute, 277 in the day, with the 60 s fixed.
DEPTH_BACKOFF_MAX = 900.0

# Ticker fields cleared when a subscription starts, so values left from an earlier subscription
# of the same contract can't pass for fresh ones (problem 2 above).
_RESET_FIELDS = ("bid", "ask", "last", "close", "bidSize", "askSize", "lastSize", "shortableShares")
_RESET_GREEKS = ("bidGreeks", "askGreeks", "lastGreeks", "modelGreeks")


@dataclass(eq=False)
class _Sub:
    contract: object
    params: tuple  # what the request asked for (route, depth rows); other params = another request
    ticker: object
    refs: int = 0  # callers reading it now
    expiry: asyncio.TimerHandle | None = None  # the linger timer, set while nobody reads it
    idle_since: float = 0.0  # when the last reader left (event-loop time)
    dead: bool = False  # IB refused or ended it: its ticker gets no more data
    # ib_async ended it on an error (STREAM_ENDING_CODES: 101, 354, 10089, ...): IB holds no
    # line for it, so there is nothing to cancel (a cancel only logs "No subscription")
    ended: bool = False


LINES_FULL = (
    "all {limit} market-data lines are in use (IB_MAX_MKT_LINES); "
    "IBKR allows 100 per account, TWS and the MCP servers included"
)
DEPTH_FULL = (
    "all {limit} market-depth lines are in use (IB_MAX_DEPTH_LINES); IBKR allows 3 at once: "
    "stop an order-book algo or the Book Recorder, or split the lines"
)


class _LineBudget:
    """One cap on the lines several pools hold together: stock and option quotes share
    ``lines``; the books have their own, ``depth_lines`` (_DepthBudget)."""

    def __init__(self, limit: int, min_idle: float = 0.0, full: str = LINES_FULL) -> None:
        self._limit = max(1, limit)
        self._cap: int | None = None  # lowered by a refusal, until _cap_until
        self._cap_until = 0.0
        self.min_idle = min_idle  # seconds a line must be unused before it is given up
        self.full = full  # the 503's text
        self.pools: list[_Pool] = []

    @property
    def limit(self) -> int:
        if self._cap is not None and time.monotonic() < self._cap_until:
            return min(self._limit, self._cap)
        return self._limit

    def used(self) -> int:
        return sum(pool.active() for pool in self.pools)

    def refused(self, contract) -> None:
        """IB had no line left for ``contract`` (error 101): stay below what
        was held, and retire the request so its next reader asks again."""
        held = max(0, self.used() - 1)  # less the refused request, which is counted in used()
        cap = max(MIN_LINES, held - LINES_SPARE)
        if self._cap is None or time.monotonic() >= self._cap_until or cap < self._cap:
            self._cap = cap
        self._cap_until = time.monotonic() + LINES_BACKOFF
        log.warning(
            "IB refused a market-data line for %s (error 101): using at most %d for %d min",
            getattr(contract, "symbol", "?"),
            self.limit,
            LINES_BACKOFF // 60,
        )
        for pool in self.pools:
            sub = pool._subs.get(getattr(contract, "conId", None))
            if sub is not None:
                sub.dead = sub.ended = True  # ib_async closed it before reporting the 101
                if sub.refs == 0:
                    pool._drop(contract.conId, sub)

    def release_idle(self) -> bool:
        """Drop the longest-idle unused line; False if every line is in use
        (or was, less than ``min_idle`` seconds ago)."""
        now = asyncio.get_running_loop().time()
        idle = [
            (sub.idle_since, pool, key, sub)
            for pool in self.pools
            for key, sub in pool._subs.items()
            if sub.refs == 0 and now - sub.idle_since >= self.min_idle
        ]
        if not idle:
            return False
        _, pool, key, sub = min(idle, key=lambda item: item[0])
        pool._drop(key, sub)
        return True

    def full_message(self) -> str:
        text = self.full.format(limit=self.limit)
        if self.limit < self._limit:
            left = max(0.0, self._cap_until - time.monotonic())
            text += f" (lowered from {self._limit} after IB refused a line, for {left:.0f} s more)"
        return text

    async def make_room(self, started: float) -> None:
        """Free a line now, or wait a moment for one; raise after LINE_WAIT (at once when
        IB left this process no line at all)."""
        if self.release_idle():
            return
        loop = asyncio.get_running_loop()
        if self.limit == 0 or loop.time() - started >= LINE_WAIT:
            raise MarketDataError(self.full_message())
        await asyncio.sleep(0.05)


class _DepthBudget(_LineBudget):
    """IB's 3 market-depth lines. A refusal (error 309) while this process holds fewer means
    another client or a TWS window holds the others: asking again every poll only repeats the
    refusal. Stay at the lines held (0 included) for DEPTH_BACKOFF, then ask IB once more; while
    the re-probes keep being refused the wait doubles, up to DEPTH_BACKOFF_MAX."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._backoff = DEPTH_BACKOFF  # the current wait
        self._refusals = 0  # refusals in the current episode
        self._last_refusal = -math.inf

    def _episode_over(self, now: float) -> bool:
        """The re-probe after the last wait drew no refusal: past the wait plus DEPTH_BACKOFF,
        the window in which a refusal still counts as the same episode (``refused``)."""
        return now - self._last_refusal > self._backoff + DEPTH_BACKOFF

    @property
    def backoff(self) -> float:
        """The current wait (s): DEPTH_BACKOFF again once the episode is over."""
        return DEPTH_BACKOFF if self._episode_over(time.monotonic()) else self._backoff

    @property
    def episode_refusals(self) -> int:
        """Refusals in the current episode; 0 once it is over (/health then shows no stale one)."""
        return 0 if self._episode_over(time.monotonic()) else self._refusals

    def refused(self, contract) -> None:
        key = getattr(contract, "conId", None)
        held = sum(
            1 for pool in self.pools for k, sub in pool._subs.items() if k != key and not sub.dead
        )
        now = time.monotonic()
        capped = self.limit < self._limit
        # The same episode: refused again while capped, or at the first re-probe after the wait
        # (within a minute of it ending). Later than that, the lines had been free: a new episode.
        again = capped or not self._episode_over(now)
        if not again:
            self._backoff, self._refusals = DEPTH_BACKOFF, 0
        elif not capped:  # a re-probe refused: wait longer before the next one
            self._backoff = min(self._backoff * 2, DEPTH_BACKOFF_MAX)
        self._refusals += 1
        self._last_refusal = now
        self._cap = held if self._cap is None or not capped else min(self._cap, held)
        # A refusal during a wait (a duplicate, or a request already in flight) keeps its end.
        if not capped:
            self._cap_until = now + self._backoff
        (log.warning if self._refusals == 1 else log.debug)(
            "IB refused a market-depth line for %s (error 309) with %d held here: another "
            "client or a TWS window holds the rest; using at most %d for %d s (refusal %d of "
            "this episode; while refused the wait doubles to %d s, later ones log at debug)",
            getattr(contract, "symbol", "?"),
            held,
            self.limit,
            self._backoff,
            self._refusals,
            DEPTH_BACKOFF_MAX,
        )
        for pool in self.pools:
            sub = pool._subs.get(key)
            if sub is not None:
                sub.dead = sub.ended = True  # refused: IB holds no line to cancel
                if sub.refs == 0:
                    pool._drop(key, sub)


class _Pool:
    linger: float = 0.0
    stream_type: type = object  # the ib_async stream kind this pool holds

    def __init__(self, budget: _LineBudget | None = None):
        self._subs: dict[int, _Sub] = {}
        self._epoch: int | None = None
        self._ib = None
        self._budget = budget
        if budget is not None:
            budget.pools.append(self)

    # --- subclass hooks ---

    def _subscribe(self, ib, contract, params):
        raise NotImplementedError

    def _cancel(self, ib, contract, params):
        raise NotImplementedError

    def _forget(self, contract) -> None:
        """Bookkeeping for a subscription that is gone (cancelled or ended by IB)."""

    # --- lifecycle ---

    def _session(self):
        """Current IB, forgetting subscriptions from a dead/reset session."""
        ib = ib_connection.get_ib()
        if ib is not self._ib or ib_connection.epoch != self._epoch:
            for sub in self._subs.values():
                if sub.expiry:
                    sub.expiry.cancel()
            self._subs.clear()
            self._ib, self._epoch = ib, ib_connection.epoch
        return ib

    @asynccontextmanager
    async def use(self, contract, params: tuple = ()):
        key = contract.conId
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + SWAP_WAIT
        while True:
            ib = self._session()
            sub = self._subs.get(key)
            if sub is not None and (sub.params != params or sub.dead):
                if sub.refs == 0 or loop.time() >= deadline:
                    self._drop(key, sub)
                    sub = None
                else:
                    await asyncio.sleep(0.05)
                    continue
            if sub is not None or self._budget is None or self._budget.used() < self._budget.limit:
                break
            await self._budget.make_room(started)  # then look again: the line may exist now

        if sub is None:
            sub = _Sub(contract, params, self._subscribe(ib, contract, params))
            self._subs[key] = sub
        sub.refs += 1
        if sub.expiry:
            sub.expiry.cancel()
            sub.expiry = None
        try:
            yield sub.ticker
        finally:
            sub.refs -= 1
            if sub.refs == 0 and sub.dead and self._subs.get(key) is sub:
                self._drop(key, sub)
            elif sub.refs == 0 and self._subs.get(key) is sub:
                sub.idle_since = loop.time()
                sub.expiry = loop.call_later(self.linger, self._expire, key, sub)

    def _expire(self, key, sub):
        if self._subs.get(key) is sub and sub.refs == 0:
            self._drop(key, sub)

    def _drop(self, key, sub):
        self._subs.pop(key, None)
        if sub.expiry:
            sub.expiry.cancel()
        ib = self._ib
        if sub.ended:
            self._forget(sub.contract)
        elif ib is not None and ib.isConnected():
            try:
                self._cancel(ib, sub.contract, sub.params)
            except Exception as e:  # never let cleanup break a request
                log.warning("Cancelling subscription for %s failed: %s", sub.contract.symbol, e)

    def stream_ended(self, stream) -> None:
        """ib_async ended one of our streams on an error (``streamErrorEvent`` with
        ``ended``): IB freed the line. Forget it now, without a cancel; a reader still
        holding it sees it dead, and the next request asks IB again. A stock's quote and
        its book share one Ticker, so the stream's kind picks the pool."""
        if not isinstance(stream, self.stream_type):
            return
        key = getattr(stream.contract, "conId", None)
        sub = self._subs.get(key)
        if sub is None or sub.ticker is not stream.ticker:
            return  # not ours, or an older subscription's stream
        sub.dead = sub.ended = True
        log.info("IB ended the %s stream of %s", type(stream).__name__, sub.contract.symbol)
        if sub.refs == 0:
            self._drop(key, sub)

    def active(self) -> int:
        return len(self._subs)

    def peek(self, contract):
        """The ticker of a live subscription to the contract, or None. Never
        subscribes: for reading what the backend already streams."""
        ib = ib_connection.get_ib()
        if ib is not self._ib or ib_connection.epoch != self._epoch:
            return None  # subscriptions of an older session
        sub = self._subs.get(getattr(contract, "conId", None))
        return None if sub is None or sub.dead else sub.ticker

    def drop_all(self) -> None:
        """Cancel and forget every subscription, so the next use re-requests
        from scratch. After a competing session lets go of the live feed,
        subscriptions IB rejected (10197) are not reliably resumed."""
        for key, sub in list(self._subs.items()):
            self._drop(key, sub)

    def drop_idle(self, contract) -> None:
        """Cancel an unused subscription so the next use is a fresh request."""
        sub = self._subs.get(contract.conId)
        if sub is not None and sub.refs == 0:
            self._drop(contract.conId, sub)


class _MktDataPool(_Pool):
    linger = MKT_LINGER
    stream_type = MarketDataStream
    generic_ticks = GENERIC_TICKS

    def _subscribe(self, ib, contract, params):
        ticker = ib.reqMktData(contract, self.generic_ticks, False, False)
        # IB's first ticks can only arrive once this returns to the event loop, and nothing here
        # awaits, so the reset can't wipe a fresh tick.
        for name in _RESET_FIELDS:
            setattr(ticker, name, math.nan)
        for name in _RESET_GREEKS:
            if hasattr(ticker, name):
                setattr(ticker, name, None)
        return ticker

    def _cancel(self, ib, contract, params):
        ib.cancelMktData(contract)

    def ticker(self, contract):
        """``async with market_data.ticker(contract) as t``: the contract's streaming Ticker.
        Keyed by the contract's exchange too: the same stock routed elsewhere (e.g. OVERNIGHT)
        is a separate subscription."""
        return self.use(contract, (contract.exchange,))


class _OptionDataPool(_MktDataPool):
    """Option quotes and IB's model greeks. IB's default tick set only: generic tick 236
    (shortable shares) is for stocks, so the stock pool's tick list can't be used."""

    linger = OPTION_LINGER
    generic_ticks = ""


class _DepthPool(_Pool):
    linger = DEPTH_LINGER
    stream_type = MarketDepthStream

    def __init__(self, budget: _LineBudget | None = None) -> None:
        super().__init__(budget)
        self._started: dict[int, float] = {}
        # conId -> when IB last sent a row change of its book (monotonic), and the handler that notes it
        self._changed: dict[int, float] = {}
        self._watchers: dict[int, tuple[object, object]] = {}
        # conId -> {reader tag (the request's X-Order-Ref, e.g. algo:top_trade_rate): last read}
        self._readers: dict[int, dict[str, float]] = {}

    def age(self, contract) -> float:
        """Seconds since this contract's current subscription started."""
        return time.monotonic() - self._started.get(contract.conId, -math.inf)

    def book_age(self, contract) -> float | None:
        """Seconds since IB last changed a row of this book (None: no change yet). The depth
        ticker is shared with the quote line, so only updates carrying depth ticks count."""
        t = self._changed.get(contract.conId)
        return None if t is None else time.monotonic() - t

    def note_reader(self, contract, reader: str | None) -> None:
        """Who read this book (``None``: a client that sends no tag)."""
        self._readers.setdefault(contract.conId, {})[reader or "untagged"] = time.monotonic()

    def streaming(self) -> list[dict]:
        """The books IB is streaming to this backend now: contract, rows, SMART or not,
        seconds since subscribed, and each reader with seconds since its last read."""
        if ib_connection.get_ib() is not self._ib or ib_connection.epoch != self._epoch:
            return []
        now = time.monotonic()
        out = []
        for key, sub in self._subs.items():
            if sub.dead:
                continue
            readers = self._readers.get(key, {})
            out.append(
                {
                    "contract": sub.contract,
                    "rows": sub.params[1],
                    "smart": sub.params[2],
                    "age_s": now - self._started.get(key, now),
                    "changed_s": now - self._changed[key] if key in self._changed else None,
                    "readers": {r: now - t for r, t in readers.items()},
                }
            )
        return out

    def _subscribe(self, ib, contract, params):
        _, num_rows, smart = params
        self._started[contract.conId] = time.monotonic()
        self._readers.pop(contract.conId, None)  # a new subscription: no reads yet
        self._changed.pop(contract.conId, None)
        # reqMktDepth clears the ticker's DOM itself.
        ticker = ib.reqMktDepth(contract, numRows=num_rows, isSmartDepth=smart)
        key = contract.conId

        def changed(t) -> None:
            if t.domTicks:
                self._changed[key] = time.monotonic()

        event = getattr(ticker, "updateEvent", None)  # None: a test's stand-in ticker
        if event is not None:
            event += changed
            self._watchers[key] = (event, changed)
        return ticker

    def _forget(self, contract) -> None:
        watcher = self._watchers.pop(contract.conId, None)
        if watcher is not None:
            event, handler = watcher
            event -= handler
        self._changed.pop(contract.conId, None)
        self._started.pop(contract.conId, None)
        self._readers.pop(contract.conId, None)

    def _cancel(self, ib, contract, params):
        self._forget(contract)
        ib.cancelMktDepth(contract, isSmartDepth=params[2])

    def ticker(self, contract, num_rows: int, smart: bool):
        return self.use(contract, (contract.exchange, num_rows, smart))


lines = _LineBudget(MAX_LINES)
market_data = _MktDataPool(lines)
ib_connection.lines_full_callbacks.append(lines.refused)
# Live feed back after a competing session: re-subscribe everything fresh.
ib_connection.data_restored_callbacks.append(market_data.drop_all)
option_data = _OptionDataPool(lines)
ib_connection.data_restored_callbacks.append(option_data.drop_all)
depth_lines = _DepthBudget(MAX_DEPTH_LINES, DEPTH_MIN_IDLE, DEPTH_FULL)
market_depth = _DepthPool(depth_lines)
ib_connection.depth_full_callbacks.append(depth_lines.refused)
# Notice 1101: IB dropped every subscription. A cancel, not just forgetting: ib_async still
# lists the streams and would hand their frozen Tickers back without asking IB again.
ib_connection.subscriptions_lost_callbacks += [
    market_data.drop_all,
    option_data.drop_all,
    market_depth.drop_all,
]
ib_connection.stream_ended_callbacks += [
    market_data.stream_ended,
    option_data.stream_ended,
    market_depth.stream_ended,
]
