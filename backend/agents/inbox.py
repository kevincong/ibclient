"""The news an agent still has to look at: a JSON file each, in one folder.

Whatever finds news puts it here (``put``). The agent takes the oldest and moves it to ``done/`` once it
has been dealt with, so nothing is lost or studied twice over a restart, and a file can be written or
read by hand."""

import hashlib
import json
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from agents.events import Event

MAX_AGE = timedelta(days=4)  # over a long weekend; older news isn't news


class Inbox:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def put(self, event: Event) -> bool:
        """False when it is here or was dealt with already."""
        name = _name(event)
        if (self.folder / name).exists() or (self.folder / "done" / name).exists():
            return False
        self.folder.mkdir(parents=True, exist_ok=True)
        draft = self.folder / f"{name}.part"
        draft.write_text(json.dumps(asdict(event) | {"time": event.time.isoformat()}, indent=1))
        draft.replace(self.folder / name)  # seen whole or not at all
        return True

    def next(self, now: datetime) -> Event | None:
        """The oldest piece of news waiting. One that is too old or can't be read is put aside."""
        for path in sorted(self.folder.glob("*.json")):
            try:
                row = json.loads(path.read_text())
                event = Event(**row | {"time": datetime.fromisoformat(row["time"])})
                fresh = now - event.time < MAX_AGE
            except ValueError, TypeError, KeyError:
                self._move(path, "unreadable")
                continue
            if fresh:
                return event
            self._move(path, "too_old")
        return None

    def done(self, event: Event) -> None:
        self._move(self.folder / _name(event), "done")

    def _move(self, path: Path, where: str) -> None:
        (self.folder / where).mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.replace(self.folder / where / path.name)


def _name(event: Event) -> str:
    """Sorted by name, files are sorted by time. The id can be any text."""
    key = hashlib.sha256(event.id.encode()).hexdigest()[:12]
    return f"{event.time:%Y%m%dT%H%M%S}-{event.symbol.replace('/', '_')}-{key}.json"
