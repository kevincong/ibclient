"""The backend's IB connection history, one JSON line per change.

When TWS stops answering, the algos pause, the recorders write nothing and a
day's trades and recordings have a hole. Which minutes were lost was only in
``logs/backend.log``, and a restart keeps only the previous start's log
(2026-12-02: after two restarts the logs began at 03:59, and the start of an
outage at 01:35 was in neither). Each change is appended to
``backtest/data/ib_events/<New York date>.jsonl`` (a recording):

- ``start`` / ``stop``: this process began / shut down cleanly (between a stop
  and the next start nothing is known);
- ``connected`` (client id) / ``lost``: the API session to TWS;
- ``connect_failed``: a connection attempt failed, written when its message
  differs from the last one written since the session was up (a retry loop
  during an outage writes one line per new error, not one per retry);
- ``server_lost`` / ``server_restored``: TWS's own link to IB's servers;
- ``data_lost`` / ``data_restored``: the live feed held by a competing login.
- ``unresponsive`` (``since`` = the first unanswered heartbeat) / ``responsive``: connected,
  but TWS stopped answering its API (a hung TWS keeps its socket open: 2026-12-01 23:29).
- ``runtime`` (``reason`` hourly / lost / stop): the IB session's ib_async counts, as
  ``/health`` ``ib_runtime`` (requests by how they ended, throttling, streams, IB error and
  warning codes) since ``since``; they grow through the session (each connection is a new
  ``IB``), so a session's last row is its total. Not a state change: outage spans ignore it.

Only the backend writes (``enable`` in its lifespan); the MCP servers share the
code but not the file. A failed write is logged and never breaks the
connection handling. ``backtest/ib_events.py`` turns a day into outage spans.
"""

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from app.core.market_calendar import NY

log = logging.getLogger(__name__)

DIR = Path(__file__).resolve().parents[2] / "backtest" / "data" / "ib_events"

_enabled = False
_last_failure: str | None = None


def enable(on: bool = True) -> None:
    global _enabled, _last_failure
    _enabled = on
    _last_failure = None


def record(event: str, **fields) -> None:
    """Append one event (no-op unless enabled)."""
    global _last_failure
    if not _enabled:
        return
    if event == "connect_failed":
        message = str(fields.get("message"))
        if message == _last_failure:
            return
        _last_failure = message
    elif event == "connected":
        _last_failure = None
    now = time.time()
    row = {
        "ts": round(now, 3),
        "ny": datetime.fromtimestamp(now, NY).strftime("%Y-%m-%d %H:%M:%S"),
        "event": event,
        "pid": os.getpid(),
        **fields,
    }
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        with open(DIR / f"{row['ny'][:10]}.jsonl", "a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError as e:
        log.warning("IB connection event not saved (%s): %s", event, e)
