"""research/judges and scripts/simulate_tick_day.py still run: a small synthetic day end to end.

Not about the numbers (the synthetic data has no edge): the judges must find their data, run to the end
and print their pre-registered verdict, and the full-day simulation must pass all its checks."""

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("numpy")
ROOT = Path(__file__).resolve().parents[2]
JUDGES = ROOT / "research" / "judges"
DAYS = ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12"]


def run(*args, **kw):
    return subprocess.run([sys.executable, *map(str, args)], capture_output=True, text=True, **kw)


def test_no_script_carries_a_personal_path():
    for f in [*JUDGES.glob("*.py"), ROOT / "scripts" / "simulate_tick_day.py"]:
        text = f.read_text()
        assert "/Users/" not in text and "/home/" not in text, f.name


def test_tick_judges_run_on_synthetic_ticks_and_print_a_verdict(tmp_path):
    out = tmp_path / "syn"
    assert run(JUDGES / "tick_synth.py", out, "3").returncode == 0
    args = ["--dir", out, ",".join(DAYS[:2]), "--", ",".join(DAYS[2:])]
    t = run(JUDGES / "tick_judge.py", *args)
    q = run(JUDGES / "qfill_judge.py", *args)
    assert t.returncode == 0 and "PRE-REGISTERED PICK" in t.stdout, t.stderr[-400:]
    assert q.returncode == 0 and "PRE-REGISTERED PICK" in q.stdout, q.stderr[-400:]
    assert "PASS" in t.stdout or "FAIL" in t.stdout


def test_the_simulated_trading_day_passes_all_its_checks():
    r = run(ROOT / "scripts" / "simulate_tick_day.py", "--scale", "0.005")
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-400:]
    assert "all checks passed" in r.stdout and "[FAIL]" not in r.stdout
    assert "sandbox deleted" in r.stdout
