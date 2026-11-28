"""Tick recorder: every quote change and every print of a couple of symbols.

It places no orders. The 5-second Quote Recorder and the 1-second books are too
coarse to test lead-lag between names or a passive fill's queue position, and
IB's historical ticks can't be paged for a whole day (1,000 ticks cover 1-2 s
of SPY quotes). This reads the backend's live tick-by-tick stream
(``/market/ticks``) every TREC_SECONDS (default 2) for TREC_SYMBOLS (default
SPY,QQQ: IB allows 5 tick-by-tick requests per account and a symbol takes 2)
and appends to ``backend/backtest/data/ticks/<NY date>/<SYMBOL>_quotes.csv``
and ``_trades.csv`` (see ``backtest/ticks.py``).

It records through the regular and extended sessions (IB sends no overnight
ticks for most names). Ticks that arrive while it is stopped are lost: the
backend keeps the newest 50,000 per symbol, and a reader that falls behind
that is told (``dropped``), which is logged.

Run (backend must be up):
    python backend/algo/utils/tick_recorder.py
"""

import asyncio
import csv
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# isort: split
from utils import BackendClient, clock, make_logger, run_algo

# isort: split
from backtest.ticks import QUOTE_FIELDS, TICK_DIR, TRADE_FIELDS
from backtest.ticks import path as tick_path

from app.core.market_calendar import NY

SYMBOLS = [
    s.strip().upper() for s in os.environ.get("TREC_SYMBOLS", "SPY,QQQ").split(",") if s.strip()
]
POLL_SECONDS = float(os.environ.get("TREC_SECONDS", "2"))
RECORD_DIR = os.environ.get("TREC_DIR", TICK_DIR)
STATUS_SECONDS = 1800

log = make_logger("tick_recorder")


class TickRecorder:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log)
        self.dir = RECORD_DIR
        self.seq = {s: 0 for s in SYMBOLS}
        self.quotes = self.trades = self.dropped = 0
        self._status_at = 0.0

    async def close(self) -> None:
        await self.backend.aclose()

    async def flatten_owned(self) -> None:
        """Nothing to close: the recorder never trades."""

    def _append(self, symbol: str, kind: str, day, fields: list[str], rows: list[list]) -> None:
        if not rows:
            return
        path = tick_path(self.dir, day, symbol, kind)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            writer = csv.writer(f)
            if new:
                writer.writerow(fields)
            writer.writerows(rows)

    async def poll(self) -> None:
        for symbol in SYMBOLS:
            data = await self.backend.ticks(symbol, self.seq[symbol])
            if data is None:
                continue
            if data.get("dropped"):
                self.dropped += data["dropped"]
                log(f"{symbol}: {data['dropped']} ticks lost between polls")
            by_day: dict = {}
            for row in data["ticks"]:
                _, kind, ts, *rest = row
                day = datetime.fromtimestamp(ts, NY).date()
                by_day.setdefault((day, kind), []).append([round(ts, 3), *rest])
            for (day, kind), rows in by_day.items():
                if kind == "q":
                    self._append(symbol, "quotes", day, QUOTE_FIELDS, rows)
                    self.quotes += len(rows)
                else:
                    self._append(symbol, "trades", day, TRADE_FIELDS, rows)
                    self.trades += len(rows)
            self.seq[symbol] = data["seq"]

    async def run(self) -> None:
        log(f"recording ticks of {', '.join(SYMBOLS)} every {POLL_SECONDS:g} s into {self.dir}")
        while True:
            started = clock.monotonic()
            try:
                await self.poll()
            except Exception as e:  # keep recording through a bad poll
                log(f"poll failed: {type(e).__name__}: {e}")
            if started - self._status_at >= STATUS_SECONDS:
                self._status_at = started
                log(f"{self.quotes} quotes, {self.trades} trades written ({self.dropped} lost)")
            await asyncio.sleep(max(0.0, POLL_SECONDS - (clock.monotonic() - started)))


def main() -> None:
    run_algo(TickRecorder(), log)


if __name__ == "__main__":
    main()
