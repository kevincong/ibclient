"""Memory Recorder: parsing ps / top, who started a process, redaction, the files, the report."""

import argparse
import csv

from backtest.recordings import sysmem

PS = """\
    1     0   20000   0.0 13-01:00:00 /sbin/launchd
  500     1 3000000   5.0 4-00:00:00 /Applications/PyCharm.app/Contents/MacOS/pycharm
  600   500    4000   0.0 4-00:00:00 /bin/zsh -l
  700   600  200000  99.0    01:10 /Users/me/proj/.venv/bin/python -m backtest sweep top_trade_rate --token abc123
  701   700 4700000 100.0    01:05 /opt/homebrew/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python -c from multiprocessing.spawn import spawn_main
  800     1   50000   0.1    10:00 /usr/libexec/small
garbage line
"""
TOP = """\
PID    MEM
701    5492M+
700    310M
500    2583M
800    512K
"""


def test_parse_top_units():
    mem = sysmem.parse_top(TOP + "1 12G\n2 1024K-\nPID MEM\n")
    assert mem[701] == 5492 and mem[500] == 2583 and mem[1] == 12 * 1024
    assert mem[2] == 1.0 and abs(mem[800] - 0.5) < 1e-9


def test_lineage_names_who_started_it():
    by_pid = {p["pid"]: p for p in sysmem.parse_ps(PS)}
    assert len(by_pid) == 6  # the garbage line is skipped
    assert sysmem.lineage(701, by_pid) == "PyCharm>zsh>python>Python"
    assert sysmem.lineage(500, by_pid) == "PyCharm"  # launchd (pid 1) left out
    helper = "/Applications/Claude.app/Contents/Frameworks/Claude Helper.app/Contents/MacOS/Claude Helper"
    assert sysmem.program(helper + " --type=gpu") == "Claude Helper"


def test_redact_home_and_secrets():
    cmd = "/Users/me/x/run --token abc123 --api-key=XYZ password=hunter2 --days 5"
    out = sysmem.redact(cmd, home="/Users/me")
    assert out == "~/x/run --token *** --api-key=*** password=*** --days 5"
    assert len(sysmem.redact("x" * 500)) == sysmem.COMMAND_CHARS


def test_sample_lists_by_footprint_over_resident(monkeypatch):
    from tools import memory_recorder as rec

    system = {"free_pct": 18.0, "swap_used_mb": 1900.0, "swap_total_mb": 2048.0}
    row, listed = rec.sample(PS, TOP, system, min_mb=300)
    # 700 holds 195 MB resident but a 310 MB footprint: listed; 800 is small
    assert [r["pid"] for r in listed] == [701, 500, 700]
    assert listed[0]["mem_mb"] == 5492 and listed[0]["rss_mb"] == round(4700000 / 1024)
    assert listed[2]["command"].endswith("--token ***")
    assert row["listed"] == 3 and row["listed_mem_mb"] == 5492 + 2583 + 310
    assert row["free_pct"] == 18.0
    # off macOS there is no footprint: resident size decides
    _, linux = rec.sample(PS, "", system, min_mb=300)
    assert [r["pid"] for r in linux] == [701, 500] and linux[0]["mem_mb"] == ""


def test_record_files_report_and_tight_log(tmp_path, monkeypatch):
    from datetime import datetime

    from app.core.market_calendar import NY
    from tools import memory_recorder as rec

    logs = []
    monkeypatch.setattr(rec, "log", logs.append)
    times = iter(datetime(2026, 12, 2, 0, m, tzinfo=NY) for m in (1, 2, 3))
    monkeypatch.setattr(rec, "now_ny", lambda: next(times))
    r = rec.MemoryRecorder(str(tmp_path))
    for free in (60.0, 12.0, 70.0):
        system = {"free_pct": free, "swap_used_mb": 100.0, "swap_total_mb": 2048.0}
        r.record(*rec.sample(PS, TOP, system, min_mb=300))
    with open(tmp_path / "2026-12-02" / "system.csv") as f:
        assert [row["free_pct"] for row in csv.DictReader(f)] == ["60.0", "12.0", "70.0"]
    assert sum("memory tight" in x for x in logs) == 1 and "Python 5492 MB" in logs[0]
    assert any("back to 70.0% free" in x for x in logs)

    text = sysmem.report("2026-12-02", tmp_path)
    assert "00:02:00 (least free memory): free 12.0%" in text
    assert text.splitlines()[2].split()[0] == "5492"  # largest first
    assert "PyCharm>zsh>python>Python" in text
    assert "00:03:00 (nearest 00:03)" in sysmem.report("2026-12-02", tmp_path, at="00:03")
    assert "no memory samples" in sysmem.report("2026-12-01", tmp_path)


def test_cli(tmp_path, capsys):
    from backtest.__main__ import cmd_memory

    (tmp_path / "2026-12-02").mkdir()
    with open(tmp_path / "2026-12-02" / "system.csv", "w", newline="") as f:
        w = csv.DictWriter(f, sysmem.SYSTEM_FIELDS)
        w.writeheader()
        w.writerow(
            {
                "ts": 1,
                "ny": "2026-12-02T08:02:00-05:00",
                "free_pct": 3,
                "swap_used_mb": 2000,
                "swap_total_mb": 2048,
                "total_rss_mb": 60000,
                "listed_mem_mb": 0,
                "listed": 0,
            }
        )
    cmd_memory(argparse.Namespace(days=[], dir=str(tmp_path), at=None, top=5))
    assert "08:02:00 (least free memory): free 3%" in capsys.readouterr().out


def test_swap_parse():
    from tools import memory_recorder as rec

    used, total = rec._swap_mb("total = 2048.00M  used = 660.31M  free = 1387.69M  (encrypted)")
    assert total == 2048.0 and abs(used - 660.31) < 1e-9
    assert rec._swap_mb("") == (None, None)


def test_registered_as_a_recorder_around_the_clock():
    from app.services.algos.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "memory_recorder")
    assert entry["trades"] is False and entry["script"] == "tools/memory_recorder.py"
    assert set(entry["records"]["sessions"]) == {"RTH", "EXT", "OVERNIGHT", "CLOSED"}


def _day(root, day, samples):
    """samples: [(HH:MM, free_pct, [(pid, lineage, mem_mb), ...]), ...] written as the recorder would."""
    from datetime import datetime

    from app.core.market_calendar import NY

    folder = root / day
    folder.mkdir(parents=True, exist_ok=True)
    with (
        open(folder / "system.csv", "w", newline="") as fs,
        open(folder / "processes.csv", "w", newline="") as fp,
    ):
        ws, wp = csv.DictWriter(fs, sysmem.SYSTEM_FIELDS), csv.DictWriter(fp, sysmem.PROC_FIELDS)
        ws.writeheader()
        wp.writeheader()
        for hhmm, free, procs in samples:
            h, m = map(int, hhmm.split(":"))
            t = datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=NY)
            stamp = {"ts": round(t.timestamp(), 1), "ny": t.isoformat(timespec="seconds")}
            ws.writerow(
                {
                    **stamp,
                    "free_pct": free,
                    "swap_used_mb": 1500,
                    "swap_total_mb": 2048,
                    "total_rss_mb": 0,
                    "listed_mem_mb": 0,
                    "listed": len(procs),
                }
            )
            for pid, lineage, mem in procs:
                wp.writerow(
                    {
                        **stamp,
                        "pid": pid,
                        "ppid": 1,
                        "mem_mb": mem,
                        "rss_mb": mem,
                        "cpu_pct": 0,
                        "elapsed": "01:00",
                        "lineage": lineage,
                        "command": "x",
                    }
                )


PYCHARM = [(500, "PyCharm", 2500)]
POOL = PYCHARM + [(700 + i, "PyCharm>zsh>python>Python", 4500) for i in range(13)]


def test_quiet_day_is_one_line(tmp_path):
    _day(
        tmp_path,
        "2026-12-03",
        [("10:00", 70, PYCHARM), ("10:01", 65, [*PYCHARM, (9, "Trader Workstation", 1600)])],
    )
    lines, tight = sysmem.daily_summary("2026-12-03", tmp_path)
    assert not tight and len(lines) == 1
    assert lines[0].startswith("[Memory] 2026-12-03: free 65% at 10:01 at worst")
    assert (
        "no tight spell. Peaks: PyCharm 2.4 GB (10:00), Trader Workstation 1.6 GB (10:01)"
        in lines[0]
    )


def test_tight_spells_name_who_held_the_memory(tmp_path):
    _day(
        tmp_path,
        "2026-12-02",
        [
            ("07:56", 70, PYCHARM),
            ("07:58", 20, POOL),
            ("07:59", 3, POOL),
            ("08:01", 15, POOL),
            ("08:10", 60, PYCHARM),
            ("23:00", 10, PYCHARM),  # a second spell, after a gap
        ],
    )
    lines, tight = sysmem.daily_summary("2026-12-02", tmp_path)
    assert tight and "2 tight spells (< 25% free)" in lines[0]
    assert (
        lines[1]
        == "- 07:58-08:01 (3 min, down to 3%): Python x13 57.1 GB (PyCharm>zsh>python), PyCharm 2.4 GB"
    )
    assert lines[2].startswith("- 23:00-23:00 (1 min, down to 10%): PyCharm 2.4 GB")
    assert lines[3].startswith("Peaks: Python 57.1 GB (07:58)")
    assert sysmem.daily_summary("2026-12-01", tmp_path) == (
        ["[Memory] 2026-12-01: no samples (the Memory Recorder wasn't running)"],
        False,
    )


def test_prune_keeps_the_last_days_and_only_reported_ones(tmp_path):
    from datetime import date

    for d in ("2026-11-20", "2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"):
        _day(tmp_path, d, [("10:00", 70, PYCHARM)])
        if d not in ("2026-11-20", "2026-11-29"):
            sysmem.mark_reported(tmp_path, d, ["x"])
    removed = sysmem.prune(tmp_path, date(2026, 12, 2), keep_days=3)
    # 11-28 reported and 4 days old; 11-29 unreported (kept until 3 + 7 days); 11-20 too old either way
    assert removed == ["2026-11-20", "2026-11-28"]
    assert sysmem.days(tmp_path) == ["2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"]
    assert sysmem.prune(tmp_path, date(2026, 12, 2), keep_days=0) == [
        "2026-11-30",
        "2026-12-01",
    ]  # never today


def test_report_posts_marks_and_retries(tmp_path, monkeypatch):
    import asyncio
    from datetime import datetime

    from app.core.market_calendar import NY
    from tools import memory_recorder as rec

    logs, posts = [], []
    monkeypatch.setattr(rec, "log", logs.append)
    monkeypatch.setattr(rec, "now_ny", lambda: datetime(2026, 12, 3, 0, 1, tzinfo=NY))
    _day(tmp_path, "2026-12-02", [("07:59", 3, POOL)])
    _day(tmp_path, "2026-12-03", [("00:00", 70, PYCHARM)])  # today: not reported yet
    answers = iter([False, True])

    async def post(channel, lines):
        posts.append((channel, lines))
        return next(answers)

    r = rec.MemoryRecorder(str(tmp_path), post=post, keep_days=3)
    asyncio.run(r.report_and_prune())
    assert posts[0][0] == "alerts" and sysmem.unreported(
        tmp_path, datetime(2026, 12, 3).date()
    ) == ["2026-12-02"]
    assert any("retrying in 15 min" in x for x in logs)
    asyncio.run(r.report_and_prune())  # inside the retry wait: nothing posted
    assert len(posts) == 1
    r._retry_at = 0.0
    asyncio.run(r.report_and_prune())
    assert len(posts) == 2 and sysmem.unreported(tmp_path, datetime(2026, 12, 3).date()) == []
    assert (tmp_path / "2026-12-02" / sysmem.REPORTED).read_text().startswith("[Memory] 2026-12-02")

    # no webhook: the run log carries the report, and the day counts as reported
    async def none(channel, lines):
        return None

    _day(tmp_path, "2026-12-01", [("10:00", 70, PYCHARM)])
    asyncio.run(rec.MemoryRecorder(str(tmp_path), post=none).report_and_prune())
    assert any(x.startswith("[Memory] 2026-12-01") for x in logs)


def test_never_backed_up(tmp_path):
    from backtest.datasets import backup_plan, classify

    assert classify("backtest/data/sysmem").tier == "state"
    (tmp_path / "backtest" / "data" / "sysmem" / "2026-12-02").mkdir(parents=True)
    (tmp_path / "backtest" / "data" / "ticks").mkdir()  # a recording, for contrast
    plan = [local for local, _ in backup_plan(str(tmp_path))]
    assert any("ticks" in x for x in plan) and not any("sysmem" in x for x in plan)
