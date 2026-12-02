"""How many backtest workers to run at once, decided from free memory as they finish.

2026-12-02 08:02: 13 Python workers of 3-5 GB each froze this 24 GB Mac (macOS killed apps
to make room). ``--jobs`` used to mean that many workers at once, whatever they weigh. Now it
is only the upper bound: the pool starts ``START`` workers, learns from each finished one how
much memory a worker takes (its peak RSS), and launches more only while

    (available memory - RESERVE_MB) / (heaviest worker seen x MARGIN)

leaves room for one more, capped by ``--jobs``. While free memory is below ``PAUSE_PCT`` %
it launches nothing new (running workers are never killed), except one when none runs, so
a run always finishes. The decision is pure (``decide``) so it is tested with fake meters.
"""

from __future__ import annotations

import os
import resource
import subprocess
import sys
from dataclasses import dataclass, field

START = int(os.environ.get("BACKTEST_START_WORKERS", "2"))
RESERVE_MB = float(os.environ.get("BACKTEST_MEM_RESERVE_GB", "4")) * 1024  # TWS, backend, apps
MARGIN = 1.3
PAUSE_PCT = 25.0


@dataclass
class Memory:
    available_mb: float | None  # None = the OS doesn't say: the cap falls back to --jobs
    free_pct: float | None


def _sysctl(name: str) -> str:
    try:
        return subprocess.run(
            ["sysctl", "-n", name], capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except OSError, subprocess.SubprocessError:
        return ""


def read_memory() -> Memory:
    """macOS: kern.memorystatus_level (the % macOS itself counts as available) of hw.memsize;
    Linux: MemAvailable."""
    if sys.platform == "darwin":
        level, total = _sysctl("kern.memorystatus_level"), _sysctl("hw.memsize")
        if not level or not total:
            return Memory(None, None)
        pct = float(level)
        return Memory(pct / 100 * int(total) / 2**20, pct)
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k] = float(v.split()[0]) / 1024
        return Memory(info["MemAvailable"], 100 * info["MemAvailable"] / info["MemTotal"])
    except OSError, KeyError, ValueError, ZeroDivisionError:
        return Memory(None, None)


def peak_rss_mb() -> float:
    """This process's peak resident memory (bytes on macOS, kB on Linux)."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 2**20 if sys.platform == "darwin" else peak / 1024


@dataclass
class WorkerCap:
    """Decides how many workers may run now; ``note_peak`` after each finished worker."""

    jobs: int
    start: int = START
    reserve_mb: float = RESERVE_MB
    margin: float = MARGIN
    pause_pct: float = PAUSE_PCT
    peak_mb: float | None = None
    last_reason: str = field(default="", init=False)

    def note_peak(self, mb: float | None) -> None:
        if mb and mb > 0:
            self.peak_mb = max(self.peak_mb or 0.0, mb)

    def decide(self, running: int, mem: Memory) -> int:
        """The number of workers that may run at once now (>= 1 when none runs)."""
        jobs = max(1, self.jobs)
        if mem.free_pct is not None and mem.free_pct < self.pause_pct:
            target, why = (
                running,
                f"free {mem.free_pct:.0f}% < {self.pause_pct:.0f}%: no new worker",
            )
        elif mem.available_mb is None:
            target, why = jobs, "free memory unknown: --jobs"
        elif self.peak_mb is None:
            target, why = min(jobs, self.start), f"first {self.start}: no worker measured yet"
        else:
            room = int(max(0.0, mem.available_mb - self.reserve_mb) // (self.peak_mb * self.margin))
            target = running + room
            why = (
                f"available {mem.available_mb / 1024:.1f} GB - reserve {self.reserve_mb / 1024:.1f}"
                f" GB fits {room} more of {self.peak_mb / 1024:.1f} GB x {self.margin}"
            )
        target = max(1 if running == 0 else 0, min(jobs, target))
        self.last_reason = why
        return target
