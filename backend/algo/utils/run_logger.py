"""Per-run file logging shared by the standalone algos.

Each algo run appends its console output to a timestamped file under
``backend/algo/logs/`` so sessions are persisted for later analysis. The sink
is opened lazily on the first log line, so merely importing an algo module
creates no file.

Opening the sink also writes ``logs/<prefix>.pid`` (removed on exit) so the
backend's ``/algos`` endpoint can tell which algos are currently running.
"""

import atexit
import csv
import os
from datetime import datetime

# backend/algo/logs (this module lives in backend/algo/utils/).
LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")

_sinks: dict[str, object] = {}


def pid_path(prefix: str) -> str:
    return os.path.join(LOG_DIR, f"{prefix}.pid")


def _write_pid(prefix: str) -> None:
    path, pid = pid_path(prefix), str(os.getpid())
    with open(path, "w") as f:
        f.write(pid)

    def remove() -> None:
        # Only remove our own marker: a newer run of the same algo may own it.
        try:
            with open(path) as f:
                if f.read().strip() == pid:
                    os.remove(path)
        except OSError:
            pass

    atexit.register(remove)


def write_atomic(path: str, text: str) -> None:
    """Replace ``path`` in one step, so a crash never leaves a half-written file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def append_journal(prefix: str, row: dict) -> None:
    """Append one trade to ``logs/<prefix>_journal.csv`` (header written once).
    Unlike the per-run logs this file spans runs, so trades accumulate into a
    dataset for tuning the algo. When the columns change, the old file is kept
    as ``.bak-<timestamp>`` so rows never land under the wrong header."""
    append_csv(f"{prefix}_journal", row)


def append_csv(name: str, row: dict) -> None:
    """Append one row to ``logs/<name>.csv``, the way append_journal does."""
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, f"{name}.csv")
    if os.path.exists(path):
        with open(path, newline="") as f:
            header = next(csv.reader(f), None)
        if header != list(row):
            os.replace(path, f"{path}.bak-{datetime.now():%Y%m%d_%H%M%S}")
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(row))
        if new:
            writer.writeheader()
        writer.writerow(row)


def write_line(prefix: str, line: str) -> None:
    """Append ``line`` to this run's log file for ``prefix`` (e.g. the algo name)."""
    sink = _sinks.get(prefix)
    if sink is None:
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, f"{prefix}_{datetime.now():%Y%m%d_%H%M%S}.log")
        sink = open(path, "a", buffering=1)  # noqa: SIM115 - line-buffered, kept open for the run
        _sinks[prefix] = sink
        _write_pid(prefix)
        print(f"logging to {path}", flush=True)
    sink.write(line + "\n")
