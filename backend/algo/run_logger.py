"""Per-run file logging shared by the standalone algos.

Each algo run appends its console output to a timestamped file under
``backend/algo/logs/`` so sessions are persisted for later analysis. The sink
is opened lazily on the first log line, so merely importing an algo module
creates no file.
"""

import os
from datetime import datetime

LOG_DIR = os.path.join(os.path.dirname(__file__), "logs")

_sinks: dict[str, object] = {}


def write_line(prefix: str, line: str) -> None:
    """Append ``line`` to this run's log file for ``prefix`` (e.g. the algo name)."""
    sink = _sinks.get(prefix)
    if sink is None:
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, f"{prefix}_{datetime.now():%Y%m%d_%H%M%S}.log")
        sink = open(path, "a", buffering=1)  # noqa: SIM115 - line-buffered, kept open for the run
        _sinks[prefix] = sink
        print(f"logging to {path}", flush=True)
    sink.write(line + "\n")
