"""``scripts/ci_check.sh`` runs CI's backend gates in CI's order, stops at the first failing step
and exits with its code: a gate chain through ``| tail`` reported tail's exit code and once hid
ruff's "Found 1 error" before a commit. The tools here are stubs; nothing real runs."""

import os
import re
import shutil
import subprocess

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPT = os.path.join(ROOT, "scripts", "ci_check.sh")
STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "{calls}"
echo "{name} output line"
if [ -n "$FAIL_MATCH" ]; then
    case "$(basename "$0") $*" in
        "$FAIL_MATCH"*) echo "{name}: Found 1 error."; exit 3 ;;
    esac
fi
"""


def project(tmp_path):
    """A project root with the script and a .venv whose tools only record their calls."""
    shutil.copytree(os.path.join(ROOT, "scripts"), tmp_path / "scripts", dirs_exist_ok=True)
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    calls = tmp_path / "calls.txt"
    for tool in ("python", "ruff", "mypy", "coverage"):
        path = bin_dir / tool
        path.write_text(STUB.format(calls=calls, name=tool))
        path.chmod(0o755)
    return tmp_path, calls


def run(root, **env):
    return subprocess.run(
        ["bash", str(root / "scripts" / "ci_check.sh")],
        capture_output=True,
        text=True,
        env={**os.environ, "FAIL_MATCH": "", **env},
        timeout=60,
    )


def test_every_gate_runs_in_ci_order_and_passes(tmp_path):
    root, calls = project(tmp_path)
    out = run(root)
    assert out.returncode == 0, out.stdout + out.stderr
    assert [line.split()[0:2] for line in calls.read_text().splitlines()] == [
        ["ruff", "check"],
        ["ruff", "format"],
        ["mypy"],
        ["coverage", "run"],
        ["coverage", "combine"],
        ["coverage", "report"],
    ]
    assert "all 6 passed" in out.stdout
    assert "PASS  ruff check" in out.stdout and "ruff output line" in out.stdout


def test_a_failing_gate_stops_the_run_with_its_exit_code(tmp_path):
    root, calls = project(tmp_path)
    out = run(root, FAIL_MATCH="ruff format")
    assert out.returncode == 3
    assert "FAIL  ruff format (exit 3" in out.stdout
    assert "Found 1 error." in out.stdout  # the failing step's own output is shown
    assert "all " not in out.stdout
    ran = [line.split()[0] for line in calls.read_text().splitlines()]
    assert ran == ["ruff", "ruff"]  # mypy and pytest never ran


def test_the_script_runs_exactly_cis_backend_commands():
    """Drift guard: each backend `run:` of ci.yml but the install is in the script, as written."""
    with open(os.path.join(ROOT, ".github", "workflows", "ci.yml")) as f:
        ci = f.read()
    backend = ci[ci.index("backend:") : ci.index("frontend:")]
    commands = [
        re.sub(r"\s+#.*$", "", m).strip()
        for m in re.findall(r"^\s*- run: (.+)$", backend, flags=re.M)
        if not m.startswith("pip install")
    ]
    assert commands, "no backend run steps found in ci.yml"
    with open(SCRIPT) as f:
        script = f.read()
    gated = re.findall(r'^step "[^"]+" "\$\{BIN\}(\S+)"(.*)$', script, flags=re.M)
    assert [f"{tool}{args}".strip() for tool, args in gated] == commands
