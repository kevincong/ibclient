"""Machine memory over time, from the Memory Recorder (``algo/utils/memory_recorder.py``).

The recorder appends, by New York date, to ``backtest/data/sysmem/<day>/``:

- ``system.csv``: one row per sample: the share of memory free (macOS's
  ``kern.memorystatus_level``, else Linux ``MemAvailable``), swap used / total, how
  much every process holds resident, and the footprint of the listed ones;
- ``processes.csv``: every process holding at least ``min_mb`` in that sample: pid,
  parent pid, ``mem_mb`` (macOS's footprint from ``top``, what Activity Monitor shows:
  compressed memory included, which is where a process's memory goes when the Mac runs
  short; empty off macOS), ``rss_mb`` (resident, ``ps``: compressed pages left out), CPU %, run time, its ``lineage`` (the program names of
  its ancestors, top first: ``pycharm>zsh>python``, which says who started it) and its
  command line, cut to 200 characters, home folder as ``~`` and secret-looking values
  (``--token X``, ``key=X`` ...) replaced by ``***``.

It answers "what held the memory when the Mac froze": ``python -m backtest memory DAY``
prints the day's tightest sample and the processes that held the most then (``--at
HH:MM`` for another moment). macOS keeps no such history itself: its Jetsam reports
name processes but not their command lines, and only once memory has already run out.
"""

import csv
import os
import re
from pathlib import Path

DIR = Path(__file__).resolve().parent / "data" / "sysmem"

SYSTEM_FIELDS = [
    "ts",
    "ny",
    "free_pct",
    "swap_used_mb",
    "swap_total_mb",
    "total_rss_mb",
    "listed_mem_mb",
    "listed",
]
PROC_FIELDS = [
    "ts",
    "ny",
    "pid",
    "ppid",
    "mem_mb",
    "rss_mb",
    "cpu_pct",
    "elapsed",
    "lineage",
    "command",
]

COMMAND_CHARS = 200
_HOME = os.path.expanduser("~")
# A value after a secret-looking flag or key: --token X, --api-key=X, password=X ...
_SECRET = re.compile(
    r"(?i)((?:--?|\b)[\w.-]*(?:token|secret|passw(?:or)?d|api[_-]?key|auth|credential)[\w.-]*"
    r"(?:=|\s+))(\S+)"
)


def redact(command: str, home: str = _HOME) -> str:
    """The command line as stored: home folder as ``~``, secret values masked, cut short."""
    if home and home != "/":
        command = command.replace(home, "~")
    command = _SECRET.sub(lambda m: m.group(1) + "***", command)
    return command[:COMMAND_CHARS]


def parse_ps(text: str) -> list[dict]:
    """Rows of ``ps -axo pid=,ppid=,rss=,pcpu=,etime=,command=`` (rss in KB)."""
    rows = []
    for line in text.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        try:
            pid, ppid, rss = int(parts[0]), int(parts[1]), int(parts[2])
            cpu = float(parts[3])
        except ValueError:
            continue
        rows.append(
            {
                "pid": pid,
                "ppid": ppid,
                "rss_mb": rss / 1024,
                "cpu_pct": cpu,
                "elapsed": parts[4],
                "command": parts[5],
            }
        )
    return rows


_UNITS = {"B": 1 / 2**20, "K": 1 / 1024, "M": 1.0, "G": 1024.0, "T": 1024.0**2}


def parse_top(text: str) -> dict[int, float]:
    """``{pid: footprint MB}`` from ``top -l 1 -stats pid,mem`` (``5492M``, ``1174M+``, ``12G``)."""
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        m = re.fullmatch(r"([\d.]+)([BKMGT])[+-]?", parts[1])
        if m:
            out[int(parts[0])] = float(m.group(1)) * _UNITS[m.group(2)]
    return out


def program(command: str) -> str:
    """The program's short name: ``/x/y/python -m z`` -> ``python``; an app -> its innermost bundle."""
    head = command.split(" -", 1)[0].strip()
    apps = re.findall(r"/([^/]+)\.app/", head)
    if apps:
        return apps[-1]  # the innermost bundle: "Claude Helper", not "Claude"
    return os.path.basename(head.split()[0]) if head else "?"


def lineage(pid: int, by_pid: dict[int, dict], depth: int = 8) -> str:
    """Program names from the topmost ancestor below launchd / init down to ``pid``."""
    chain = []
    seen = set()
    while pid in by_pid and pid not in seen and pid > 1 and len(chain) < depth:
        seen.add(pid)
        row = by_pid[pid]
        chain.append(program(row["command"]))
        pid = row["ppid"]
    return ">".join(reversed(chain))


def read(day: str, name: str, root: Path = DIR) -> list[dict]:
    path = Path(root) / day / name
    if not path.exists():
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def days(root: Path = DIR) -> list[str]:
    try:
        return sorted(p.name for p in Path(root).iterdir() if p.is_dir())
    except FileNotFoundError:
        return []


def report(day: str, root: Path = DIR, at: str | None = None, top: int = 12) -> str:
    """The day's tightest sample (lowest free %), or the one nearest ``at`` (HH:MM), with
    the processes holding the most memory in it."""
    system = read(day, "system.csv", root)
    if not system:
        return f"{day}: no memory samples in {root}"
    free = [float(r["free_pct"]) for r in system if r["free_pct"] not in ("", None)]
    lines = [
        f"{day}: {len(system)} samples, {system[0]['ny'][11:19]}-{system[-1]['ny'][11:19]}"
        + (f", free memory {min(free):.0f}%-{max(free):.0f}%" if free else "")
    ]
    if at:
        target = at if len(at) > 5 else at + ":00"
        pick = min(system, key=lambda r: abs(_secs(r["ny"][11:19]) - _secs(target)))
        why = f"nearest {at}"
    else:
        pick = min(system, key=lambda r: float(r["free_pct"] or 101))
        why = "least free memory"
    lines.append(
        f"{pick['ny'][11:19]} ({why}): free {pick['free_pct']}%, swap {pick['swap_used_mb']} of "
        f"{pick['swap_total_mb']} MB, all processes {float(pick['total_rss_mb']) / 1024:.1f} GB resident"
    )
    procs = [r for r in read(day, "processes.csv", root) if r["ts"] == pick["ts"]]
    procs.sort(key=lambda r: -_mb(r))
    for r in procs[:top]:
        lines.append(
            f"  {_mb(r):7.0f} MB  pid {r['pid']:>6}  up {r['elapsed']:>11}  "
            f"{r['lineage'][-45:]:45}  {r['command'][:90]}"
        )
    if len(procs) > top:
        rest = sum(_mb(r) for r in procs[top:])
        lines.append(f"  ... {len(procs) - top} more listed processes, {rest:.0f} MB")
    return "\n".join(lines)


def _mb(row: dict) -> float:
    """A process's footprint where ``top`` gave one, else its resident size."""
    return float(row.get("mem_mb") or row["rss_mb"])


def _secs(hms: str) -> int:
    h, m, s = (int(x) for x in hms.split(":"))
    return h * 3600 + m * 60 + s
