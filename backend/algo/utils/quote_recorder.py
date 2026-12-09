"""Quote recorder — saves top-of-book quotes around the clock.

It places no orders. It exists to check the simulator's spread model outside
the regular session, where it was never fitted: every QREC_SECONDS (default
5) it reads ``/market/quote`` for QREC_SYMBOLS (default SOXL, SOXS, SPY,
QQQ, TSLA, NVDA: what the extended-hours algos trade, plus the index ETFs)
and appends a row per symbol to
``backend/backtest/data/quotes/<NY date>/<SYMBOL>.csv`` (see
``backtest/quotes.py``). ``python -m backtest spreads`` compares them with the
simulator by time window (overnight, pre-market, regular, after hours).

Follow mode (``QREC_FOLLOW``, default ``top_trade_rate``; empty = off): every
QREC_FOLLOW_SECONDS (default 1) it also reads the quote of each symbol those
algos' ownership ledgers hold (``logs/<key>.owned.json``, read only, re-read
every 5 s; at most QREC_FOLLOW_MAX = 8, the newest fills first, since each
holds a quote line) into ``backend/backtest/data/quotes_held/<NY date>/<SYMBOL>.csv``,
with the touch's sizes (``bid_size`` / ``ask_size``): what the book's top did
while a position was open, for exit research. A symbol held by hand isn't in
a ledger and isn't followed.

It records in every session, including CLOSED (IB's overnight quotes start
moving before the 20:00 session opens on Sunday). Each symbol holds one
streaming quote line (of IB_MAX_MKT_LINES) while it runs. Rows the backend
couldn't fill are still written, with the error in ``data_type``, so gaps
can be told from a quiet market.

Run (backend must be up):
    python backend/algo/utils/quote_recorder.py
"""

import asyncio
import csv
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# isort: split
from utils import BackendClient, OwnershipLedger, clock, make_logger, now_ny, run_algo
from utils import session as market_session

# isort: split
from backtest.quotes import FIELDS, HELD_DIR, QUOTE_DIR

DEFAULT_SYMBOLS = "SOXL,SOXS,SPY,QQQ,TSLA,NVDA"
SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get("QREC_SYMBOLS", DEFAULT_SYMBOLS).split(",")
    if s.strip()
]
POLL_SECONDS = float(os.environ.get("QREC_SECONDS", "5"))
RECORD_DIR = os.environ.get("QREC_DIR", QUOTE_DIR)
FOLLOW = [
    k.strip() for k in os.environ.get("QREC_FOLLOW", "top_trade_rate").split(",") if k.strip()
]
FOLLOW_SECONDS = float(os.environ.get("QREC_FOLLOW_SECONDS", "1"))
HELD_RECORD_DIR = os.environ.get("QREC_HELD_DIR", HELD_DIR)
LEDGER_SECONDS = 5.0  # how often the followed ledgers are re-read
# at most this many held symbols (newest fills first): each one holds a streaming quote line, out of the
# backend's 50 that top trade rate's quote sampling also uses (it held up to 13 positions at once, 11-27)
FOLLOW_MAX = int(os.environ.get("QREC_FOLLOW_MAX", "8"))
STATUS_SECONDS = 1800  # how often a progress line is logged

log = make_logger("quote_recorder")


class QuoteRecorder:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log)
        self.dir = RECORD_DIR
        self.held_dir = HELD_RECORD_DIR
        self.ledger_dir: str | None = None  # None: the algos' own logs folder (read only)
        self.held: list[str] = []
        self.held_rows = 0
        self._ledgers_at = -LEDGER_SECONDS
        self._capped = 0  # held count last logged as over FOLLOW_MAX
        self.rows = 0
        self.failed = 0
        self._status_at = 0.0

    async def close(self) -> None:
        await self.backend.aclose()

    async def flatten_owned(self) -> None:
        """Nothing to close: the recorder never trades."""

    @staticmethod
    def _append(root: str, symbol: str, row: dict) -> None:
        folder = os.path.join(root, row["ny"][:10])
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{symbol}.csv")
        fields = FIELDS
        if os.path.exists(path) and os.path.getsize(path):
            with open(path, newline="") as f:  # a file started with fewer columns keeps them
                fields = next(csv.reader(f), []) or FIELDS
        with open(path, "a", newline="") as f:
            writer = csv.DictWriter(f, fields, extrasaction="ignore")
            if fields is FIELDS:
                writer.writeheader()
            writer.writerow(row)

    async def _record(self, root: str, symbols: list[str]) -> int:
        """One quote per symbol into ``root``; returns how many came back empty."""
        quotes = await asyncio.gather(*(self.backend.quote(s) for s in symbols))
        now = now_ny()
        stamp = {
            "ts": round(now.timestamp(), 1),
            "ny": now.isoformat(timespec="seconds"),
            "session": market_session(now),
        }
        failed = 0
        for symbol, quote in zip(symbols, quotes, strict=True):
            if quote is None:
                failed += 1
                quote = {"data_type": "error"}
            self._append(root, symbol, {**quote, **stamp})
        return failed

    async def poll(self) -> None:
        self.failed += await self._record(self.dir, SYMBOLS)
        self.rows += len(SYMBOLS)

    def held_symbols(self) -> list[str]:
        """What the followed algos' ledgers hold now (re-read every LEDGER_SECONDS; read only)."""
        if clock.monotonic() - self._ledgers_at >= LEDGER_SECONDS:
            self._ledgers_at = clock.monotonic()
            newest: dict[str, float] = {}
            for key in FOLLOW:
                ledger = OwnershipLedger(key, self.ledger_dir)  # reads the file, never writes it
                for symbol, entry in ledger._data.items():
                    if entry.get("shares"):
                        when = float(entry.get("updated") or 0.0)
                        newest[symbol] = max(when, newest.get(symbol, when))
            picked = sorted(newest, key=lambda s: -newest[s])[:FOLLOW_MAX]
            if len(newest) > FOLLOW_MAX and len(newest) != self._capped:
                log(
                    f"{len(newest)} held symbols: following the {FOLLOW_MAX} newest (QREC_FOLLOW_MAX)"
                )
            self._capped = len(newest) if len(newest) > FOLLOW_MAX else 0
            self.held = sorted(picked)
        return self.held

    async def poll_held(self) -> None:
        symbols = self.held_symbols()
        if symbols:
            await self._record(self.held_dir, symbols)
            self.held_rows += len(symbols)

    async def follow(self) -> None:
        log(
            f"following {', '.join(FOLLOW)}'s holdings every {FOLLOW_SECONDS:g} s into {self.held_dir}"
        )
        while True:
            started = clock.monotonic()
            try:
                await self.poll_held()
            except Exception as e:  # keep following through a bad poll
                log(f"held poll failed: {type(e).__name__}: {e}")
            await asyncio.sleep(max(0.0, FOLLOW_SECONDS - (clock.monotonic() - started)))

    async def run(self) -> None:
        if FOLLOW:
            await asyncio.gather(self.record_loop(), self.follow())
        else:
            await self.record_loop()

    async def record_loop(self) -> None:
        log(f"recording {', '.join(SYMBOLS)} every {POLL_SECONDS:g} s into {self.dir}")
        while True:
            started = clock.monotonic()
            try:
                await self.poll()
            except Exception as e:  # keep recording through a bad poll
                log(f"poll failed: {type(e).__name__}: {e}")
            if started - self._status_at >= STATUS_SECONDS:
                self._status_at = started
                log(
                    f"{self.rows} rows written ({self.failed} without a quote), "
                    f"{self.held_rows} held-position rows"
                )
            await asyncio.sleep(max(0.0, POLL_SECONDS - (clock.monotonic() - started)))


def main() -> None:
    run_algo(QuoteRecorder(), log)


if __name__ == "__main__":
    main()
