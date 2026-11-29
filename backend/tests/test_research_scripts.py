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


def test_mm_judge_runs_on_synthetic_ticks_and_finds_no_edge(tmp_path):
    out = tmp_path / "syn"
    assert run(JUDGES / "tick_synth.py", out, "0").returncode == 0
    r = run(JUDGES / "mm_judge.py", "--dir", out, ",".join(DAYS[:2]), "--", ",".join(DAYS[2:]))
    assert r.returncode == 0 and "PRE-REGISTERED PICK" in r.stdout, r.stderr[-400:]
    assert "=> PASS" not in r.stdout  # no edge in the data: it must not pass


def test_the_simulated_trading_day_passes_all_its_checks():
    r = run(ROOT / "scripts" / "simulate_tick_day.py", "--scale", "0.005")
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-400:]
    assert "all checks passed" in r.stdout and "[FAIL]" not in r.stdout
    assert "sandbox deleted" in r.stdout


# --- the experiment registry ---------------------------------------------------------------------


def _registry():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_registry", ROOT / "research" / "check_registry.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_real_registry_is_valid_and_lists_every_judge():
    reg = _registry()
    assert reg.check() == []


def test_the_registry_checker_catches_each_kind_of_mistake(tmp_path):
    reg = _registry()
    judges = tmp_path / "judges"
    judges.mkdir()
    (judges / "a_judge.py").write_text("")
    (judges / "orphan_judge.py").write_text("")
    head = "<!-- registry:start -->\n| " + " | ".join(reg.COLUMNS) + " |\n|" + "---|" * 9 + "\n"
    good = "| R1 | 2026-11-28 | q | d | 1 | yes | FAIL | e | judges/a_judge.py |\n"
    bad = [
        ("| R1 | 2026-11-28 | q | d | 1 | yes | FAIL | e | judges/a_judge.py |\n", "duplicate ID"),
        ("| R2 | 28-11-2026 | q | d | 1 | yes | FAIL | e | none |\n", "not YYYY-MM-DD"),
        ("| R3 | 2026-11-28 | q | d | 1 | yes | MAYBE | e | none |\n", "verdict"),
        ("| R4 | 2026-11-28 | q | d | 1 | sort of | FAIL | e | none |\n", "pre-reg"),
        (
            "| R5 | 2026-11-28 | q | d | 1 | yes | FAIL | e | judges/missing.py |\n",
            "does not exist",
        ),
        ("| R6 | 2026-11-28 | q | d | 1 | yes | FAIL | e | somewhere |\n", "script must be"),
        ("| R7 | 2026-11-28 | q | d | 1 | n/a | PASS | e | none |\n", "needs pre-reg yes or no"),
        ("| R8 | 2026-11-28 | q | d | 1 | yes | FAIL | e |\n", "columns"),
        (
            "| R2 | 2026-11-28 | q | d | 1 | yes | OPEN | e | none |\n| R2 | 2026-11-28 | q | d | 1 | yes | OPEN | e | none |\n",
            "duplicate ID",
        ),
    ]
    for row, expect in bad:
        path = tmp_path / "REGISTRY.md"
        path.write_text(head + good + row + "<!-- registry:end -->\n")
        problems = reg.check(str(path), str(judges))
        assert any(expect in p for p in problems), (expect, problems)
        assert any(
            "orphan_judge.py is not listed" in p for p in problems
        )  # an unlisted judge is flagged
    path.write_text(
        head
        + good
        + "| R2 | 2026-11-28 | q | d | 1 | yes | OPEN | e | judges/orphan_judge.py |\n<!-- registry:end -->\n"
    )
    assert reg.check(str(path), str(judges)) == []
