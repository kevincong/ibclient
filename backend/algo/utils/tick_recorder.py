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

A restarted recorder reads the backend's buffer from the start, and a restarted
backend's stream starts its sequence again: either way it skips the rows a file
already holds (those stamped before its last row, and copies of that second's
rows), until the first newer one (12-07 16:05: a restart appended ~31 s of
SPY / QQQ ticks twice and that day failed `tickcheck`'s order check).

Run (backend must be up):
    python backend/algo/utils/tick_recorder.py
"""

import asyncio
import csv
import io
import os
import sys
from collections import Counter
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
TAIL_BYTES = 1 << 20  # the end of a file read to resume it (doubled until it holds a whole second)

log = make_logger("tick_recorder")


class TickRecorder:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log)
        self.dir = RECORD_DIR
        self.seq = {s: 0 for s in SYMBOLS}
        self.quotes = self.trades = self.dropped = self.resent = 0
        # path -> (last ts on disk, its rows as written) while resuming that file; None = resumed
        self._resume: dict[str, tuple[float, Counter] | None] = {}
        self._status_at = 0.0

    async def close(self) -> None:
        await self.backend.aclose()

    async def flatten_owned(self) -> None:
        """Nothing to close: the recorder never trades."""

    def _skip_written(self, path: str, rows: list[list]) -> list[list]:
        """``rows`` less the ones ``path`` already holds, while this run resumes the file."""
        if path not in self._resume:
            self._resume[path] = _tail(path)
        tail = self._resume[path]
        if tail is None:
            return rows
        last, same = tail
        skip = 0
        for row in rows:
            ts = float(row[0])
            if ts > last:
                break
            if ts == last:
                key = _as_written(row)
                if not same[key]:
                    break
                same[key] -= 1
            skip += 1
        if skip < len(rows):
            self._resume[path] = None  # a row the file lacks: the rest is new
        self.resent += skip
        return rows[skip:]

    def _append(self, symbol: str, kind: str, day, fields: list[str], rows: list[list]) -> int:
        """Appends the rows ``path`` doesn't hold yet; returns how many it wrote."""
        path = tick_path(self.dir, day, symbol, kind)
        rows = self._skip_written(path, rows)
        if not rows:
            return 0
        os.makedirs(os.path.dirname(path), exist_ok=True)
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            writer = csv.writer(f)
            if new:
                writer.writerow(fields)
            writer.writerows(rows)
        return len(rows)

    async def poll(self) -> None:
        for symbol in SYMBOLS:
            data = await self.backend.ticks(symbol, self.seq[symbol])
            if data is None:
                continue
            if data["seq"] < self.seq[symbol]:  # the backend restarted: a new stream, new numbers
                log(f"{symbol}: tick stream restarted (seq {self.seq[symbol]} -> {data['seq']})")
                self.seq[symbol] = 0
                for key in [
                    k for k in self._resume if os.path.basename(k).startswith(f"{symbol}_")
                ]:
                    del self._resume[key]  # re-read the files' ends
                data = await self.backend.ticks(symbol, 0)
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
                    self.quotes += self._append(symbol, "quotes", day, QUOTE_FIELDS, rows)
                else:
                    self.trades += self._append(symbol, "trades", day, TRADE_FIELDS, rows)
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
                log(
                    f"{self.quotes} quotes, {self.trades} trades written ({self.dropped} lost, "
                    f"{self.resent} already on disk skipped)"
                )
            await asyncio.sleep(max(0.0, POLL_SECONDS - (clock.monotonic() - started)))


def _as_written(row: list) -> tuple:
    """A row as the csv file holds it (all text; None -> ''): how it compares with a file's rows."""
    buf = io.StringIO()
    csv.writer(buf).writerow(row)
    return tuple(next(csv.reader([buf.getvalue()])))


def _tail(path: str) -> tuple[float, Counter] | None:
    """The last timestamp in a recording file and the rows stamped with it, as written; None
    for a missing or empty file. Reads the end only, more until it holds that whole second."""
    if not os.path.exists(path):
        return None
    size, want = os.path.getsize(path), TAIL_BYTES
    while True:
        with open(path, "rb") as f:
            f.seek(max(0, size - want))
            text = f.read().decode("utf-8", errors="replace")
        lines = text.splitlines()
        if size > want:
            lines = lines[1:]  # may start mid-row
        rows = [r for r in csv.reader(lines) if r and r[0] != "ts"]
        rows = [r for r in rows if _is_number(r[0])]
        if not rows:
            return None
        last = float(rows[-1][0])
        whole = size <= want or any(float(r[0]) != last for r in rows)
        if whole:
            return last, Counter(tuple(r) for r in rows if float(r[0]) == last)
        want *= 2


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def main() -> None:
    run_algo(TickRecorder(), log)


if __name__ == "__main__":
    main()
