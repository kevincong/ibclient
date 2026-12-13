"""Tick-by-tick quote and trade streams, buffered so a recorder can poll them.

IB's historical ticks are no way to build a tick history: a request returns
1,000 ticks (1-2 s of SPY quotes, ~25 s of its trades) and is paced at about
60 a 10 minutes. Only a live ``reqTickByTickData`` stream sees every quote
change and every print (with exchange and condition codes), so the Tick
Recorder reads this one.

IB allows 5 tick-by-tick requests per account at once (error 10190 above
that); a symbol takes two (``BidAsk`` and ``AllLast``), so the default
budget, ``IB_MAX_TICK_STREAMS`` = 4, is two symbols and leaves one request
for TWS. A symbol over the budget is a 503, not a request IB would refuse.

Each stream keeps the newest ``BUFFER`` ticks with a running sequence
number: a reader passes the last ``seq`` it saw and gets what came after
(``dropped`` > 0 says the buffer overran between two reads). A stream with no
reader for ``LINGER`` seconds is cancelled.
"""

import asyncio
import contextlib
import logging
import os
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from ib_async import TickByTickAllLast, TickByTickBidAsk

from app.core.errors import MarketDataError
from app.core.ib_connection import ib_connection

log = logging.getLogger(__name__)

MAX_STREAMS = int(os.environ.get("IB_MAX_TICK_STREAMS", "4"))
REQUESTS_PER_SYMBOL = 2  # BidAsk + AllLast
BUFFER = 50_000
LINGER = 60.0
KINDS = ("BidAsk", "AllLast")


@dataclass(eq=False)
class _Stream:
    contract: Any  # an ib_async Contract and Ticker; the library is untyped for what we use
    ticker: Any
    buf: deque = field(default_factory=lambda: deque(maxlen=BUFFER))
    seq: int = 0
    handler: Any = None
    expiry: Any = None  # the call_later handle that cancels an idle stream


def _row(tick) -> tuple | None:
    """(kind, epoch seconds, ...) for one ib_async tick; None for other kinds."""
    if isinstance(tick, TickByTickBidAsk):
        return (
            "q",
            tick.time.timestamp(),
            tick.bidPrice,
            tick.askPrice,
            tick.bidSize,
            tick.askSize,
        )
    if isinstance(tick, TickByTickAllLast):
        attr = tick.tickAttribLast
        return (
            "t",
            tick.time.timestamp(),
            tick.price,
            tick.size,
            tick.exchange,
            tick.specialConditions,
            int(bool(getattr(attr, "unreported", False))),
            int(bool(getattr(attr, "pastLimit", False))),
        )
    return None


class TickStreams:
    def __init__(self, max_streams: int = MAX_STREAMS) -> None:
        self.max_streams = max_streams
        self._streams: dict[int, _Stream] = {}
        self._ib = None
        self._epoch: int | None = None

    def _session(self):
        ib = ib_connection.get_ib()
        if ib is not self._ib or ib_connection.epoch != self._epoch:
            if ib is self._ib:
                # Notice 1101 before ib_async 3.2 (see market_data._Pool._session): cancel,
                # so ib_async forgets the dropped streams and the next read asks IB again.
                for key, stream in list(self._streams.items()):
                    self._drop(key, stream)
            for stream in self._streams.values():
                if stream.expiry:
                    stream.expiry.cancel()
            self._streams.clear()  # the old session's requests died with it
            self._ib, self._epoch = ib, ib_connection.epoch
        return ib

    def active(self) -> int:
        return len(self._streams)

    def _start(self, ib, contract) -> _Stream:
        if (len(self._streams) + 1) * REQUESTS_PER_SYMBOL > self.max_streams:
            raise MarketDataError(
                f"Tick-by-tick budget is full ({len(self._streams)} symbols streaming; IB allows "
                f"{self.max_streams} requests, {REQUESTS_PER_SYMBOL} per symbol)"
            )
        ticker = ib.reqTickByTickData(contract, "BidAsk", 0, False)
        ib.reqTickByTickData(contract, "AllLast", 0, False)
        stream = _Stream(contract, ticker)

        def on_update(t) -> None:  # tickByTicks is cleared at the next network read: copy now
            for tick in t.tickByTicks:
                row = _row(tick)
                if row is not None:
                    stream.seq += 1
                    stream.buf.append((stream.seq, *row))

        stream.handler = on_update
        ticker.updateEvent += on_update
        self._streams[contract.conId] = stream
        log.info("tick stream started: %s", contract.symbol)
        return stream

    def _drop(self, key: int, stream: _Stream) -> None:
        self._streams.pop(key, None)
        if stream.expiry:
            stream.expiry.cancel()
        with contextlib.suppress(Exception):  # never let cleanup break a request
            stream.ticker.updateEvent -= stream.handler
        ib = self._ib
        if ib is not None and ib.isConnected():
            for kind in KINDS:
                try:
                    ib.cancelTickByTickData(stream.contract, kind)
                except Exception as e:
                    log.warning(
                        "Cancelling %s ticks for %s failed: %s", kind, stream.contract.symbol, e
                    )
        log.info("tick stream stopped: %s", stream.contract.symbol)

    def _expire(self, key: int, stream: _Stream) -> None:
        if self._streams.get(key) is stream:
            self._drop(key, stream)

    def read(self, contract, since: int = 0, limit: int = 20_000) -> dict:
        """Ticks with ``seq`` > ``since`` (oldest first, at most ``limit``),
        starting the stream on the first call."""
        ib = self._session()
        stream = self._streams.get(contract.conId)
        if stream is None:
            stream = self._start(ib, contract)
        if stream.expiry:
            stream.expiry.cancel()
        stream.expiry = asyncio.get_running_loop().call_later(
            LINGER, self._expire, contract.conId, stream
        )
        first = stream.buf[0][0] if stream.buf else stream.seq + 1
        dropped = max(0, first - since - 1) if since else 0
        rows = [r for r in stream.buf if r[0] > since][:limit]
        return {"symbol": contract.symbol, "seq": stream.seq, "dropped": dropped, "ticks": rows}

    def drop_all(self) -> None:
        for key, stream in list(self._streams.items()):
            self._drop(key, stream)


tick_streams = TickStreams()
ib_connection.data_restored_callbacks.append(tick_streams.drop_all)
