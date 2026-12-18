"""An algo's once-a-day decisions, persisted across restarts (``logs/<owner>.day.json``).

ORB allows one attempt per symbol per day and gap continuation one entry pass per day. Both
kept that in memory only, so a restart (a deploy, a crash, Stop then Start) forgot it and the
algo could trade the same day again: ORB re-entering a breakout it had already been stopped
out of, gap running a second pass beside the first one's positions.

The file holds one trading day: ``{"day": "YYYY-MM-DD", ...}``. ``load`` of any other day
reads as nothing (a new day starts clean), and so does a missing or unreadable file: it never
raises, so a corrupt file can't stop an algo from starting. Writes are atomic
(``run_logger.write_atomic``).
"""

import json
import os
from datetime import date

from utils import run_logger


class DayState:
    def __init__(self, owner: str, log_dir: str | None = None) -> None:
        self.path = os.path.join(log_dir or run_logger.LOG_DIR, f"{owner}.day.json")

    def load(self, day: date) -> dict:
        """What was saved for ``day``; {} for another day, no file or an unreadable one."""
        try:
            with open(self.path) as f:
                data = json.load(f)
        except OSError, ValueError:
            return {}
        if not isinstance(data, dict) or data.get("day") != day.isoformat():
            return {}
        return {k: v for k, v in data.items() if k != "day"}

    def save(self, day: date, **values: object) -> bool:
        """Replace the file with ``values`` for ``day``. False when the write failed, which
        is not fatal: the algo keeps its in-memory state, and on a restart its fills
        backstop the file (``fills.traded_today``)."""
        try:
            run_logger.write_atomic(
                self.path, json.dumps({"day": day.isoformat(), **values}, sort_keys=True)
            )
        except OSError:
            return False
        return True
