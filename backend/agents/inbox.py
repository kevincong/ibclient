"""The news an agent still has to look at: a JSON file each, in one folder.

Whatever finds news puts it here (``put``). Once it has been dealt with it moves to a folder inside
(``done``, ``not_traded``, ``too_old``), so nothing is lost or studied twice over a restart, and a file
can be written or read by hand."""

import hashlib
import json
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

from agents.events import Event
from app.core.market_calendar import NY, close_shifted, is_trading_day

ASIDE = ("done", "not_traded", "too_old", "unreadable")
DAY_ENDS = time(15, 45)  # news after this is for the next trading day; moves with an early close


def fresh_since(now: datetime) -> datetime:
    """News counts for one trading day: what came out since the end of the one before. On a Monday
    morning that is since Friday 15:45."""
    day = now.date()
    if not is_trading_day(day) or now < _day_ends(day):
        day -= timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return _day_ends(day)


def _day_ends(day: date) -> datetime:
    noon = datetime.combine(day, time(12), NY)
    return datetime.combine(day, close_shifted(DAY_ENDS, noon), NY)


class Inbox:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def knows(self, event: Event) -> bool:
        """It is waiting here or was dealt with already."""
        return any((self.folder / where / _name(event)).exists() for where in ("", *ASIDE))

    def put(self, event: Event) -> bool:
        if self.knows(event):
            return False
        self.folder.mkdir(parents=True, exist_ok=True)
        draft = self.folder / f"{_name(event)}.part"
        draft.write_text(json.dumps(asdict(event) | {"time": event.time.isoformat()}, indent=1))
        draft.replace(self.folder / _name(event))  # seen whole or not at all
        return True

    def waiting(self, now: datetime) -> list[Event]:
        """What still has to be looked at, oldest first. News that is too old or can't be read is put
        aside."""
        events = []
        for path in sorted(self.folder.glob("*.json")):
            try:
                row = json.loads(path.read_text())
                event = Event(**row | {"time": datetime.fromisoformat(row["time"])})
                fresh = event.time >= fresh_since(now)
            except ValueError, TypeError, KeyError:
                self._move(path, "unreadable")
                continue
            if fresh:
                events.append(event)
            else:
                self._move(path, "too_old")
        return events

    def aside(self, event: Event, where: str = "done") -> None:
        self._move(self.folder / _name(event), where)

    def _move(self, path: Path, where: str) -> None:
        assert where in ASIDE
        (self.folder / where).mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.replace(self.folder / where / path.name)


def _name(event: Event) -> str:
    """Sorted by name, files are sorted by time. The id can be any text."""
    key = hashlib.sha256(event.id.encode()).hexdigest()[:12]
    return f"{event.time:%Y%m%dT%H%M%S}-{event.symbol.replace('/', '_')}-{key}.json"
