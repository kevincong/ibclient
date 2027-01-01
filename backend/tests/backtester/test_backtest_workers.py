"""The backtest pool sizes itself from free memory (backtest/sim/workers.py).

2026-12-02 08:02: 13 Python workers of 3-5 GB froze the 24 GB Mac. ``--jobs`` (default: one
per CPU) used to start that many workers whatever they weighed."""

import itertools
import time
from pathlib import Path

from backtest.sim import runner
from backtest.sim.workers import Memory, WorkerCap

GB = 1024.0


def cap(**kw):
    return WorkerCap(**{"jobs": 10, "start": 2, "reserve_mb": 4 * GB, "margin": 1.3, **kw})


def test_starts_small_until_a_worker_is_measured():
    assert cap().decide(0, Memory(20 * GB, 80)) == 2
    assert cap(jobs=1).decide(0, Memory(20 * GB, 80)) == 1


def test_fits_as_many_as_free_memory_allows_after_a_measurement():
    c = cap()
    c.note_peak(4 * GB)
    # (20 - 4) GB / (4 GB x 1.3) = 3 more beside the 2 running
    assert c.decide(2, Memory(20 * GB, 80)) == 5
    assert "fits 3 more" in c.last_reason
    c.note_peak(2 * GB)  # the heaviest worker seen decides
    assert c.peak_mb == 4 * GB
    assert c.decide(0, Memory(100 * GB, 90)) == 10  # never above --jobs


def test_tight_memory_starts_nothing_new_but_never_stalls():
    c = cap()
    c.note_peak(4 * GB)
    assert c.decide(3, Memory(6 * GB, 20)) == 3  # below 25% free: keep the 3, add none
    assert c.decide(3, Memory(5 * GB, 40)) == 3  # room for 0 more
    assert c.decide(0, Memory(1 * GB, 5)) == 1  # nothing running: one, so the run finishes


def test_unknown_memory_falls_back_to_jobs():
    assert cap().decide(0, Memory(None, None)) == 10


def fake_task(task):
    """Module-level so spawned workers can import it. With ``together`` it stays until that many
    tasks of its ``group`` have begun (a file each in ``dir``; gives up after 30 s), so "these ran
    at the same time" doesn't depend on how fast a busy machine starts processes."""
    began = time.time()
    if together := task.get("together"):
        (Path(task["dir"]) / f"{task['group']}-{task['label']}").touch()
        deadline = time.monotonic() + 30
        while len(list(Path(task["dir"]).glob(f"{task['group']}-*"))) < together:
            if time.monotonic() > deadline:
                break
            time.sleep(0.01)
    return {"label": task["label"], "began": began, "ended": time.time()}, 3 * GB


def test_run_many_holds_to_one_worker_when_memory_is_short_and_keeps_order(tmp_path):
    pair = {"dir": str(tmp_path), "group": "first", "together": 2}
    tasks = [{"label": f"d{i}", **(pair if i < 2 else {})} for i in range(4)]
    said = []
    # 6 GB available: after the first measurement (3 GB x 1.3), (6 - 4) GB fits none beside it
    out = runner.run_many(tasks, 8, fn=fake_task, meter=lambda: Memory(6 * GB, 50), say=said.append)
    assert [r["label"] for r in out] == ["d0", "d1", "d2", "d3"]
    spans = sorted((r["began"], r["ended"]) for r in out)
    # the first 2 start together (nothing measured yet), then one at a time
    assert spans[1][0] < spans[0][1]
    assert all(later[0] >= earlier[1] - 0.05 for earlier, later in itertools.pairwise(spans[1:]))
    assert said[0].startswith("workers: 2 at once (first 2")
    assert any(s.startswith("workers: 1 at once") or "fits 0 more" in s for s in said)


def test_run_many_uses_the_room_there_is(tmp_path):
    rest = {"dir": str(tmp_path), "group": "rest", "together": 4}
    tasks = [{"label": f"d{i}", **(rest if i >= 2 else {})} for i in range(6)]
    out = runner.run_many(
        tasks, 6, fn=fake_task, meter=lambda: Memory(64 * GB, 90), say=lambda s: None
    )
    spans = sorted((r["began"], r["ended"]) for r in out)
    overlap = max(sum(1 for b, e in spans if b <= t < e) for t, _ in spans)
    assert overlap >= 4  # after the first measurement, plenty of room: the other four run together
