"""What the agents did and what it cost, appended to ``<root>/<New York date>/``:

- ``calls.jsonl``: a line per paid model call, written at once, so the day's spending survives a
  restart and a crash loop can't outspend the daily cap;
- ``runs.jsonl``: a line per run with its whole conversation, tool calls included, so any decision
  can be read back;
- ``orders.jsonl``: a line per order a decision led to, in each account, with what became of it;
- ``events.jsonl``: a line per piece of news and look at its stock: the numbers, or why it isn't traded;
- ``forecasts.jsonl``: a line per forecast, with the prices it was made at;
- ``scores.jsonl``: the same line again once it is over, with what the prices did (``score.py``). It is in
  the folder of the day it was measured.

The folder is the real day, also when the clock is simulated: that is the day the money is spent.
"""

import json
import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path

from app.core.market_calendar import NY

log = logging.getLogger(__name__)

DIR = Path(__file__).resolve().parents[1] / "backtest" / "data" / "agent_desk"


class Journal:
    def __init__(self, root: Path = DIR) -> None:
        self.root = root
        self._day, self._read, self._spent = "", 0, 0.0

    def _today(self) -> str:
        return datetime.now(NY).date().isoformat()

    def spent_today(self) -> float:
        """$ of model calls so far today, by every process that writes to this folder: agents running
        side by side (a paper and a live one, say) share one cap."""
        if (day := self._today()) != self._day:
            self._day, self._read, self._spent = day, 0, 0.0
        try:
            with open(self.root / day / "calls.jsonl", "rb") as f:
                f.seek(self._read)
                new = f.read()
        except FileNotFoundError:
            return self._spent
        new = new[: new.rfind(b"\n") + 1]  # a line another process is still writing waits
        self._read += len(new)
        self._spent += sum(float(row.get("cost_usd") or 0) for row in _rows(new.decode()))
        return self._spent

    def call(self, row: dict) -> None:
        self._append("calls.jsonl", row)

    def run(self, row: dict) -> None:
        self._append("runs.jsonl", row)

    def order(self, row: dict) -> None:
        self._append("orders.jsonl", row)

    def event(self, row: dict) -> None:
        self._append("events.jsonl", row)

    def forecast(self, row: dict) -> None:
        self._append("forecasts.jsonl", row)

    def score(self, row: dict) -> None:
        self._append("scores.jsonl", row)

    def read(self, name: str, day: str) -> list[dict]:
        """A day's rows."""
        path = self.root / day / name
        return _rows(path.read_text()) if path.exists() else []

    def last_days(self, name: str, days: int) -> list[dict]:
        """The rows of the last ``days`` days, today included, oldest first."""
        today = date.fromisoformat(self._today())
        return [
            row
            for n in range(days - 1, -1, -1)
            for row in self.read(name, (today - timedelta(days=n)).isoformat())
        ]

    def all(self, name: str) -> list[dict]:
        """The rows of every day, oldest first."""
        return [
            row for path in sorted(self.root.glob(f"*/{name}")) for row in _rows(path.read_text())
        ]

    def _append(self, name: str, row: dict) -> None:
        """One write per line, so lines of several processes don't mix. A failed write raises: a cost
        that can't be saved must not go unnoticed."""
        folder = self.root / self._today()
        folder.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(row, default=str) + "\n").encode()
        fd = os.open(folder / name, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)


def _rows(text: str) -> list[dict]:
    """The rows of a file's lines. One cut short by a crash is skipped."""
    rows = []
    for line in text.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            log.warning("unreadable journal line skipped (%d characters)", len(line))
    return rows
