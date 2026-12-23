"""What the agents did and what it cost, appended to ``<root>/<New York date>/``:

- ``calls.jsonl``: a line per paid model call, written at once, so the day's spending survives a
  restart and a crash loop can't outspend the daily cap;
- ``runs.jsonl``: a line per run with its whole conversation, tool calls included, so any decision
  can be read back.

The folder is the real day, also when the clock is simulated: that is the day the money is spent.
"""

import json
import logging
from datetime import datetime
from pathlib import Path

from app.core.market_calendar import NY

log = logging.getLogger(__name__)

DIR = Path(__file__).resolve().parents[1] / "backtest" / "data" / "agent_desk"


class Journal:
    def __init__(self, root: Path = DIR) -> None:
        self.root = root
        self._day = ""
        self._spent = 0.0

    def _today(self) -> str:
        return datetime.now(NY).date().isoformat()

    def spent_today(self) -> float:
        """$ of model calls so far today, a previous process's included."""
        if (day := self._today()) != self._day:
            self._day, self._spent = day, 0.0
            for row in self.read("calls.jsonl", day):
                self._spent += float(row.get("cost_usd") or 0)
        return self._spent

    def call(self, row: dict) -> None:
        self.spent_today()  # the day may have changed
        self._spent += float(row["cost_usd"])
        self._append("calls.jsonl", row)

    def run(self, row: dict) -> None:
        self._append("runs.jsonl", row)

    def read(self, name: str, day: str) -> list[dict]:
        """A day's rows. A line cut short by a crash is skipped."""
        rows = []
        try:
            lines = (self.root / day / name).read_text().splitlines()
        except FileNotFoundError:
            return []
        for line in lines:
            try:
                rows.append(json.loads(line))
            except ValueError:
                log.warning("%s/%s: unreadable line skipped", day, name)
        return rows

    def _append(self, name: str, row: dict) -> None:
        folder = self.root / self._today()
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / name, "a") as f:
            f.write(json.dumps(row, default=str) + "\n")
