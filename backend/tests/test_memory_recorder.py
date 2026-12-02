"""Memory Recorder: parsing ps / top, who started a process, redaction, the files, the report."""

import argparse
import csv

from backtest import sysmem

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
    from utils import memory_recorder as rec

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
    from utils import memory_recorder as rec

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
    from utils import memory_recorder as rec

    used, total = rec._swap_mb("total = 2048.00M  used = 660.31M  free = 1387.69M  (encrypted)")
    assert total == 2048.0 and abs(used - 660.31) < 1e-9
    assert rec._swap_mb("") == (None, None)


def test_registered_as_a_recorder_around_the_clock():
    from app.services.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "memory_recorder")
    assert entry["trades"] is False and entry["script"] == "utils/memory_recorder.py"
    assert set(entry["records"]["sessions"]) == {"RTH", "EXT", "OVERNIGHT", "CLOSED"}
