"""Per-run file logging shared by the standalone algos.

Each algo run appends its console output to a timestamped file under
``backend/algo/logs/`` so sessions are persisted for later analysis. The sink
is opened lazily on the first log line, so merely importing an algo module
creates no file.

Opening the sink also writes ``logs/<prefix>.pid`` (removed on exit) so the
backend's ``/algos`` endpoint can tell which algos are currently running.

Only the algo's own run opens them: the process that runs its module as the
script (``__main__``; the backend, the dashboard and a hand run all start it
so). Any other process that imports the module and logs (a check, an analysis,
a one-off command) prints to its console only: a log line there used to open a
second run log and take over the running algo's pid marker, then delete it on
exit, so ``/algos`` showed a running recorder as stopped (12-05; a failed
Discord note did the same before 12-01). See ``register``.
"""

import atexit
import csv
import os
from datetime import datetime

# backend/algo/logs (this module lives in backend/algo/utils/).
LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")

_sinks: dict[str, object] = {}
_registered: set[str] = set()  # prefixes with a logger (make_logger)
_main: set[str] = set()  # ... made by the script this process runs


def register(prefix: str, module: str | None) -> None:
    """Record which module made ``prefix``'s logger (``runtime.make_logger``): a prefix whose
    logger was made only by imported modules never opens a run log or a pid marker here."""
    _registered.add(prefix)
    if module == "__main__":
        _main.add(prefix)


def owns_run_log(prefix: str) -> bool:
    """Whether this process may open ``prefix``'s run log and pid marker: it runs the algo's
    script, or no logger registered the prefix (a direct ``write_line`` caller)."""
    return prefix in _main or prefix not in _registered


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
        if not owns_run_log(prefix):
            return  # imported, not run: the console line (make_logger) is all
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, f"{prefix}_{datetime.now():%Y%m%d_%H%M%S}.log")
        sink = open(path, "a", buffering=1)  # noqa: SIM115 - line-buffered, kept open for the run
        _sinks[prefix] = sink
        _write_pid(prefix)
        print(f"logging to {path}", flush=True)
    sink.write(line + "\n")
