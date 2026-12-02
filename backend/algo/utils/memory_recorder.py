"""Memory recorder — what holds this machine's memory, minute by minute.

It places no orders and needs no backend. Every MEMREC_SECONDS (default 60) it
samples the machine (free memory %, swap) and every process holding at least
MEMREC_MIN_MB (default 300) of memory, with its command line and its lineage
(``pycharm>zsh>Python``: who started it), into
``backend/backtest/data/sysmem/<NY date>/`` (see ``backtest/sysmem.py``). While
free memory is under MEMREC_TIGHT_PCT (default 25%) it samples every
MEMREC_TIGHT_SECONDS (default 10), since that's when it matters, and logs the top
holders once per tight spell.

Why: on 2026-12-02 macOS ran out of memory (a Jetsam report at 08:02: thirteen
Python processes of 3-5 GB each on a 24 GB Mac) and apps froze, but nothing said
which program had started them. ``python -m backtest memory DAY`` now answers that.

Each sample costs about 0.3 s of CPU (``ps`` + ``top``).

Run:
    python backend/algo/utils/memory_recorder.py
"""

import asyncio
import contextlib
import csv
import os
import platform
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# isort: split
from utils import clock, make_logger, now_ny, run_algo

# isort: split
from backtest import sysmem

POLL_SECONDS = float(os.environ.get("MEMREC_SECONDS", "60"))
TIGHT_SECONDS = float(os.environ.get("MEMREC_TIGHT_SECONDS", "10"))
TIGHT_PCT = float(os.environ.get("MEMREC_TIGHT_PCT", "25"))
MIN_MB = float(os.environ.get("MEMREC_MIN_MB", "300"))
RECORD_DIR = os.environ.get("MEMREC_DIR", str(sysmem.DIR))
STATUS_SECONDS = 3600
MACOS = platform.system() == "Darwin"

log = make_logger("memory_recorder")


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except OSError, subprocess.SubprocessError:
        return ""


def _swap_mb(text: str) -> tuple[float | None, float | None]:
    """``total = 2048.00M  used = 660.31M  free = ...`` (``sysctl -n vm.swapusage``)."""
    vals = {}
    parts = text.replace("=", " ").split()
    for key in ("total", "used"):
        if key in parts:
            raw = parts[parts.index(key) + 1]
            unit = raw[-1].upper()
            with contextlib.suppress(ValueError):
                vals[key] = float(raw[:-1]) * sysmem._UNITS.get(unit, 1.0)
    return vals.get("used"), vals.get("total")


def system_memory() -> dict:
    """Free memory % and swap used / total (MB); None where the OS doesn't say."""
    if MACOS:
        level = _run(["sysctl", "-n", "kern.memorystatus_level"]).strip()
        used, total = _swap_mb(_run(["sysctl", "-n", "vm.swapusage"]))
        return {
            "free_pct": float(level) if level else None,
            "swap_used_mb": used,
            "swap_total_mb": total,
        }
    info = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k] = float(v.split()[0]) / 1024  # kB -> MB
    except OSError:
        return {"free_pct": None, "swap_used_mb": None, "swap_total_mb": None}
    total = info.get("MemTotal")
    return {
        "free_pct": round(100 * info["MemAvailable"] / total, 1)
        if total and "MemAvailable" in info
        else None,
        "swap_used_mb": info.get("SwapTotal", 0) - info.get("SwapFree", 0),
        "swap_total_mb": info.get("SwapTotal"),
    }


def sample(
    ps_text: str, top_text: str, system: dict, min_mb: float = MIN_MB
) -> tuple[dict, list[dict]]:
    """One sample: the system row and the rows of the processes holding at least ``min_mb``."""
    procs = sysmem.parse_ps(ps_text)
    footprint = sysmem.parse_top(top_text)
    by_pid = {p["pid"]: p for p in procs}
    listed = []
    for p in procs:
        mem = footprint.get(p["pid"])
        if max(mem or 0.0, p["rss_mb"]) < min_mb:
            continue
        listed.append(
            {
                "pid": p["pid"],
                "ppid": p["ppid"],
                "mem_mb": "" if mem is None else round(mem),
                "rss_mb": round(p["rss_mb"]),
                "cpu_pct": p["cpu_pct"],
                "elapsed": p["elapsed"],
                "lineage": sysmem.lineage(p["pid"], by_pid),
                "command": sysmem.redact(p["command"]),
            }
        )
    listed.sort(key=lambda r: -(r["mem_mb"] or r["rss_mb"]))
    row = {
        **{k: ("" if v is None else round(v, 1)) for k, v in system.items()},
        "total_rss_mb": round(sum(p["rss_mb"] for p in procs)),
        "listed_mem_mb": round(sum(r["mem_mb"] or r["rss_mb"] for r in listed)),
        "listed": len(listed),
    }
    return row, listed


class MemoryRecorder:
    def __init__(self, folder: str = RECORD_DIR) -> None:
        self.dir = folder
        self.samples = 0
        self._status_at = -float(STATUS_SECONDS)
        self._tight = False

    async def close(self) -> None:
        """Nothing to close: no backend connection."""

    async def flatten_owned(self) -> None:
        """Nothing to close: the recorder never trades."""

    def _append(self, day: str, name: str, fields: list[str], rows: list[dict]) -> None:
        folder = os.path.join(self.dir, day)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            writer = csv.DictWriter(f, fields, extrasaction="ignore")
            if new:
                writer.writeheader()
            writer.writerows(rows)

    def record(self, row: dict, listed: list[dict]) -> None:
        now = now_ny()
        ny = now.isoformat(timespec="seconds")
        stamp = {"ts": round(now.timestamp(), 1), "ny": ny}
        day = ny[:10]
        self._append(day, "system.csv", sysmem.SYSTEM_FIELDS, [{**row, **stamp}])
        self._append(day, "processes.csv", sysmem.PROC_FIELDS, [{**r, **stamp} for r in listed])
        self.samples += 1
        free = row.get("free_pct")
        tight = free not in ("", None) and float(free) < TIGHT_PCT
        if tight and not self._tight:
            heads = ", ".join(
                f"{r['lineage'].split('>')[-1]} {r['mem_mb'] or r['rss_mb']} MB" for r in listed[:5]
            )
            log(f"memory tight: {free}% free, swap {row.get('swap_used_mb')} MB; top: {heads}")
        elif self._tight and not tight:
            log(f"memory back to {free}% free")
        self._tight = tight

    async def poll(self) -> None:
        ps_text, top_text, system = await asyncio.gather(
            asyncio.to_thread(_run, ["ps", "-axo", "pid=,ppid=,rss=,pcpu=,etime=,command="]),
            asyncio.to_thread(
                _run, ["top", "-l", "1", "-o", "mem", "-n", "60", "-stats", "pid,mem"]
            )
            if MACOS
            else asyncio.sleep(0, ""),
            asyncio.to_thread(system_memory),
        )
        self.record(*sample(ps_text, top_text, system))

    async def run(self) -> None:
        log(
            f"recording processes over {MIN_MB:g} MB every {POLL_SECONDS:g} s "
            f"({TIGHT_SECONDS:g} s under {TIGHT_PCT:g}% free) into {self.dir}"
        )
        while True:
            started = clock.monotonic()
            try:
                await self.poll()
            except Exception as e:  # keep recording through a bad sample
                log(f"sample failed: {type(e).__name__}: {e}")
            if started - self._status_at >= STATUS_SECONDS:
                self._status_at = started
                log(f"{self.samples} samples written")
            every = TIGHT_SECONDS if self._tight else POLL_SECONDS
            await asyncio.sleep(max(0.0, every - (clock.monotonic() - started)))


def main() -> None:
    run_algo(MemoryRecorder(), log)


if __name__ == "__main__":
    main()
