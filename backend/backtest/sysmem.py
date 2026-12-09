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

The samples are not kept: after midnight the recorder posts ``daily_summary`` of each
finished day to Discord, marks the day reported (``reported.txt`` in its folder) and
``prune`` deletes reported days older than the last ``keep_days`` (3), so a freeze noticed
the next morning can still be looked at minute by minute. Never backed up (``state`` tier).
"""

import os
import re
import shutil
import statistics
from datetime import date
from pathlib import Path

from . import columnar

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
    path = str(Path(root) / day / name)
    if not columnar.exists(path, recording=True):
        return []
    return list(columnar.dict_rows(path, recording=True))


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


REPORTED = "reported.txt"
SPELL_GAP_S = 180  # samples further apart than this end a tight spell (the recorder was off)


def _gb(mb: float) -> str:
    return f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb:.0f} MB"


def _holders(procs: list[dict], n: int) -> str:
    """The top ``n`` programs in one sample, a program's processes summed: ``Python x13 55.0 GB
    (PyCharm>zsh>python)``; the lineage says who started them."""
    groups: dict[tuple[str, str], list[float]] = {}
    for r in procs:
        chain = r["lineage"].split(">")
        groups.setdefault((chain[-1], ">".join(chain[:-1])), []).append(_mb(r))
    ranked = sorted(groups.items(), key=lambda kv: -sum(kv[1]))[:n]
    out = []
    for (name, parents), mbs in ranked:
        count = f" x{len(mbs)}" if len(mbs) > 1 else ""
        out.append(f"{name}{count} {_gb(sum(mbs))}" + (f" ({parents})" if parents else ""))
    return ", ".join(out)


def daily_summary(day: str, root: Path = DIR, tight_pct: float = 25.0) -> tuple[list[str], bool]:
    """Discord lines for one finished day and whether memory got tight.

    A quiet day is one line: the lowest free %, and the programs with the highest peak.
    A tight day adds a line per spell (consecutive samples under ``tight_pct``% free):
    when, how long, the lowest free %, and what held the memory at that moment."""
    system = read(day, "system.csv", root)
    if not system:
        return [f"[Memory] {day}: no samples (the Memory Recorder wasn't running)"], False
    rows = [r for r in system if r["free_pct"] not in ("", None)]
    procs = read(day, "processes.csv", root)
    by_ts: dict[str, list[dict]] = {}
    for r in procs:
        by_ts.setdefault(r["ts"], []).append(r)
    # each program's highest summed footprint in any one sample
    peaks: dict[str, tuple[float, str]] = {}
    for ts, group in by_ts.items():
        sums: dict[str, float] = {}
        for r in group:
            name = r["lineage"].split(">")[-1]
            sums[name] = sums.get(name, 0.0) + _mb(r)
        for name, mb in sums.items():
            if mb > peaks.get(name, (0.0, ""))[0]:
                peaks[name] = (mb, ts)
    ny = {r["ts"]: r["ny"][11:16] for r in system}
    top = sorted(peaks.items(), key=lambda kv: -kv[1][0])[:5]
    biggest = ", ".join(f"{name} {_gb(mb)} ({ny.get(ts, '?')})" for name, (mb, ts) in top)
    span = f"{system[0]['ny'][11:16]}-{system[-1]['ny'][11:16]}"
    if not rows:
        return [
            f"[Memory] {day}: {len(system)} samples {span}, no free-memory reading; peaks: {biggest}"
        ], False
    low = min(rows, key=lambda r: float(r["free_pct"]))
    med = statistics.median(float(r["free_pct"]) for r in rows)
    swap = max((float(r["swap_used_mb"]) for r in rows if r["swap_used_mb"]), default=0.0)
    head = (
        f"[Memory] {day}: free {float(low['free_pct']):.0f}% at {low['ny'][11:16]} at worst "
        f"(median {med:.0f}%, swap up to {_gb(swap)}; {len(system)} samples {span})"
    )
    spells: list[list[dict]] = []
    for r in rows:
        if float(r["free_pct"]) >= tight_pct:
            continue
        if spells and float(r["ts"]) - float(spells[-1][-1]["ts"]) <= SPELL_GAP_S:
            spells[-1].append(r)
        else:
            spells.append([r])
    if not spells:
        return [f"{head}; no tight spell. Peaks: {biggest}"], False
    lines = [
        f"{head}; {len(spells)} tight spell{'s' if len(spells) > 1 else ''} (< {tight_pct:g}% free):"
    ]
    for spell in spells:
        worst = min(spell, key=lambda r: float(r["free_pct"]))
        minutes = max(1, round((float(spell[-1]["ts"]) - float(spell[0]["ts"])) / 60))
        lines.append(
            f"- {spell[0]['ny'][11:16]}-{spell[-1]['ny'][11:16]} ({minutes} min, down to "
            f"{float(worst['free_pct']):.0f}%): {_holders(by_ts.get(worst['ts'], []), 3)}"
        )
    lines.append(f"Peaks: {biggest}")
    return lines, True


def prune(root: Path, today: date, keep_days: int) -> list[str]:
    """Delete the reported day folders older than the last ``keep_days`` days (0: every
    reported day before today), and any folder older than ``keep_days`` + 7 days whether
    reported or not, so a Discord outage can't make the folder grow forever."""
    removed = []
    for day in days(root):
        try:
            d = date.fromisoformat(day)
        except ValueError:
            continue
        age = (today - d).days
        reported = (Path(root) / day / REPORTED).exists()
        if (reported and age > keep_days and d < today) or age > keep_days + 7:
            shutil.rmtree(Path(root) / day, ignore_errors=True)
            removed.append(day)
    return removed


def unreported(root: Path, today: date) -> list[str]:
    """Finished days (before ``today``) not yet reported."""
    return [
        d for d in days(root) if d < today.isoformat() and not (Path(root) / d / REPORTED).exists()
    ]


def mark_reported(root: Path, day: str, lines: list[str]) -> None:
    (Path(root) / day / REPORTED).write_text("\n".join(lines) + "\n")
