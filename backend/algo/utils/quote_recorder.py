"""Quote recorder — saves top-of-book quotes around the clock.

It places no orders. It exists to check the simulator's spread model outside
the regular session, where it was never fitted: every QREC_SECONDS (default
5) it reads ``/market/quote`` for QREC_SYMBOLS (default SOXL, SOXS, SPY,
QQQ, TSLA, NVDA: what the extended-hours algos trade, plus the index ETFs)
and appends a row per symbol to
``backend/backtest/data/quotes/<NY date>/<SYMBOL>.csv`` (see
``backtest/quotes.py``). ``python -m backtest spreads`` compares them with the
simulator by time window (overnight, pre-market, regular, after hours).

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
from utils import BackendClient, clock, make_logger, now_ny, run_algo
from utils import session as market_session

# isort: split
from backtest.quotes import FIELDS, QUOTE_DIR

DEFAULT_SYMBOLS = "SOXL,SOXS,SPY,QQQ,TSLA,NVDA"
SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get("QREC_SYMBOLS", DEFAULT_SYMBOLS).split(",")
    if s.strip()
]
POLL_SECONDS = float(os.environ.get("QREC_SECONDS", "5"))
RECORD_DIR = os.environ.get("QREC_DIR", QUOTE_DIR)
STATUS_SECONDS = 1800  # how often a progress line is logged

log = make_logger("quote_recorder")


class QuoteRecorder:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log)
        self.dir = RECORD_DIR
        self.rows = 0
        self.failed = 0
        self._status_at = 0.0

    async def close(self) -> None:
        await self.backend.aclose()

    async def flatten_owned(self) -> None:
        """Nothing to close: the recorder never trades."""

    def _append(self, symbol: str, row: dict) -> None:
        folder = os.path.join(self.dir, row["ny"][:10])
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{symbol}.csv")
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            writer = csv.DictWriter(f, FIELDS, extrasaction="ignore")
            if new:
                writer.writeheader()
            writer.writerow(row)

    async def poll(self) -> None:
        quotes = await asyncio.gather(*(self.backend.quote(s) for s in SYMBOLS))
        now = now_ny()
        stamp = {
            "ts": round(now.timestamp(), 1),
            "ny": now.isoformat(timespec="seconds"),
            "session": market_session(now),
        }
        for symbol, quote in zip(SYMBOLS, quotes, strict=True):
            if quote is None:
                self.failed += 1
                quote = {"data_type": "error"}
            self._append(symbol, {**quote, **stamp})
            self.rows += 1

    async def run(self) -> None:
        log(f"recording {', '.join(SYMBOLS)} every {POLL_SECONDS:g} s into {self.dir}")
        while True:
            started = clock.monotonic()
            try:
                await self.poll()
            except Exception as e:  # keep recording through a bad poll
                log(f"poll failed: {type(e).__name__}: {e}")
            if started - self._status_at >= STATUS_SECONDS:
                self._status_at = started
                log(f"{self.rows} rows written ({self.failed} without a quote)")
            await asyncio.sleep(max(0.0, POLL_SECONDS - (clock.monotonic() - started)))


def main() -> None:
    run_algo(QuoteRecorder(), log)


if __name__ == "__main__":
    main()
