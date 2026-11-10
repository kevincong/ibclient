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
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass

from app.core.ib_connection import ib_connection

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

_RESET_FIELDS = ("bid", "ask", "last", "close", "bidSize", "askSize", "lastSize", "shortableShares")
_RESET_GREEKS = ("bidGreeks", "askGreeks", "lastGreeks", "modelGreeks")


@dataclass(eq=False)
class _Sub:
    contract: object
    params: tuple
    ticker: object
    refs: int = 0
    expiry: asyncio.TimerHandle | None = None


class _Pool:
    linger: float = 0.0

    def __init__(self):
        self._subs: dict[int, _Sub] = {}
        self._epoch: int | None = None
        self._ib = None

    # --- subclass hooks ---

    def _subscribe(self, ib, contract, params):
        raise NotImplementedError

    def _cancel(self, ib, contract, params):
        raise NotImplementedError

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
        deadline = loop.time() + SWAP_WAIT
        while True:
            ib = self._session()
            sub = self._subs.get(key)
            if sub is None or sub.params == params:
                break
            if sub.refs == 0 or loop.time() >= deadline:
                self._drop(key, sub)
                sub = None
                break
            await asyncio.sleep(0.05)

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
            if sub.refs == 0 and self._subs.get(key) is sub:
                sub.expiry = loop.call_later(self.linger, self._expire, key, sub)

    def _expire(self, key, sub):
        if self._subs.get(key) is sub and sub.refs == 0:
            self._drop(key, sub)

    def _drop(self, key, sub):
        self._subs.pop(key, None)
        if sub.expiry:
            sub.expiry.cancel()
        ib = self._ib
        if ib is not None and ib.isConnected():
            try:
                self._cancel(ib, sub.contract, sub.params)
            except Exception as e:  # never let cleanup break a request
                log.warning("Cancelling subscription for %s failed: %s", sub.contract.symbol, e)

    def active(self) -> int:
        return len(self._subs)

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
    generic_ticks = GENERIC_TICKS

    def _subscribe(self, ib, contract, params):
        ticker = ib.reqMktData(contract, self.generic_ticks, False, False)
        # No await between request and reset, so no fresh tick can be wiped.
        for name in _RESET_FIELDS:
            setattr(ticker, name, math.nan)
        for name in _RESET_GREEKS:
            if hasattr(ticker, name):
                setattr(ticker, name, None)
        return ticker

    def _cancel(self, ib, contract, params):
        ib.cancelMktData(contract)

    def ticker(self, contract):
        """``async with market_data.ticker(contract) as t`` — a live Ticker."""
        return self.use(contract, (contract.exchange,))


class _OptionDataPool(_MktDataPool):
    """Option quotes + IB model greeks (default tick set: tick 236 is a
    stock-only generic tick)."""

    linger = OPTION_LINGER
    generic_ticks = ""


class _DepthPool(_Pool):
    linger = DEPTH_LINGER

    def __init__(self) -> None:
        super().__init__()
        self._started: dict[int, float] = {}

    def age(self, contract) -> float:
        """Seconds since this contract's current subscription started."""
        return time.monotonic() - self._started.get(contract.conId, -math.inf)

    def _subscribe(self, ib, contract, params):
        _, num_rows, smart = params
        self._started[contract.conId] = time.monotonic()
        # reqMktDepth clears the ticker's DOM itself.
        return ib.reqMktDepth(contract, numRows=num_rows, isSmartDepth=smart)

    def _cancel(self, ib, contract, params):
        self._started.pop(contract.conId, None)
        ib.cancelMktDepth(contract, isSmartDepth=params[2])

    def ticker(self, contract, num_rows: int, smart: bool):
        return self.use(contract, (contract.exchange, num_rows, smart))


market_data = _MktDataPool()
# Live feed back after a competing session: re-subscribe everything fresh.
ib_connection.data_restored_callbacks.append(market_data.drop_all)
option_data = _OptionDataPool()
ib_connection.data_restored_callbacks.append(option_data.drop_all)
market_depth = _DepthPool()
