"""Every shell script in scripts/ is executable in git: a routine that calls one by path (the after-close and
tick-close jobs) otherwise fails with 'permission denied' (exit 126), as tick_close.sh did on 2026-12-07."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_shell_scripts_are_executable_in_git():
    out = subprocess.run(
        ["git", "ls-files", "-s", "scripts"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    modes = {line.split("\t")[1]: line.split()[0] for line in out.splitlines()}
    shell = {p: m for p, m in modes.items() if p.endswith(".sh")}
    assert shell, "no shell scripts found"
    assert {p for p, m in shell.items() if m != "100755"} == set()
