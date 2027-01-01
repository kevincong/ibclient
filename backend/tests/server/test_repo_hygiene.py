"""Repository checks that protect local, git-ignored state.

A symlink that git would commit (tracked, or untracked and not ignored) can
land at a path that is a real git-ignored folder on another checkout. Pulling
it there makes git delete that folder's ignored contents to make room: PR #88
committed a test worktree's ``backend/backtest/data`` link and a pull wiped the
bar data and order-book recordings. Test worktrees link data and node_modules;
those links must stay ignored.
"""

import os
import shutil
import subprocess

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), "..", ".."))


def _git(*args: str) -> list[str]:
    out = subprocess.run(
        ["git", "-C", ROOT, *args], capture_output=True, text=True, check=True
    ).stdout
    return [line for line in out.split("\0") if line]


@pytest.mark.skipif(
    shutil.which("git") is None or not os.path.exists(os.path.join(ROOT, ".git")),
    reason="not a git checkout",
)
def test_git_would_commit_no_symlinks():
    paths = _git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    links = [p for p in paths if os.path.islink(os.path.join(ROOT, p))]
    assert not links, f"symlinks git would commit (ignore or remove them): {links}"


@pytest.mark.skipif(
    shutil.which("git") is None or not os.path.exists(os.path.join(ROOT, ".git")),
    reason="not a git checkout",
)
def test_shell_scripts_can_be_run():
    """They are documented as ./start.sh and scripts/x.sh. PR #517's edit of start.sh dropped its
    executable bit, and nothing noticed: the tests run it through bash."""
    rows = _git("ls-files", "-z", "--stage", "*.sh")  # "<mode> <hash> <stage>\t<path>"
    modes = {row.split("\t")[1]: row.split()[0] for row in rows}
    assert "start.sh" in modes
    assert [path for path, mode in modes.items() if mode != "100755"] == []


@pytest.mark.skipif(
    shutil.which("git") is None or not os.path.exists(os.path.join(ROOT, ".git")),
    reason="not a git checkout",
)
def test_local_state_folders_are_ignored_even_as_links():
    """The rules must match these paths as files or links, not only as
    directories: a trailing slash (``data/``) lets a symlink through."""
    for path in ("backend/backtest/data", "backend/backtest/results", "backend/algo/logs"):
        ok = subprocess.run(
            ["git", "-C", ROOT, "check-ignore", "-q", "--no-index", path]
        ).returncode
        assert ok == 0, f"{path} is not ignored as a file/link"


def test_backend_reload_ignores_research_output_and_algos(tmp_path):
    """The live backend reloads on its own code only: a .py written to the research
    output, the data, the algos, the tests or research/ must not restart it (and its
    IB session); app and backtest code must. Reads start.sh's own uvicorn options."""
    import re
    from pathlib import Path

    from uvicorn.config import Config
    from uvicorn.supervisors.watchfilesreload import FileFilter

    with open(os.path.join(ROOT, "start.sh")) as f:
        script = f.read()
    assert re.search(
        r'mkdir -p "\$PROJECT_DIR/backend/\$dir"', script
    )  # uvicorn fails on a missing one
    watch = re.search(r'--reload-dir "\$PROJECT_DIR/(\S+?)"', script).group(1)
    skipped = re.search(r"for dir in (.*?); do", script).group(1).split()
    assert "nohup uvicorn" in script and '"${reload_args[@]}"' in script
    reload_dirs = [str(tmp_path / watch)]
    excludes = [str(tmp_path / watch / d) for d in skipped]
    for d in excludes:
        os.makedirs(d)
    config = Config("main:app", reload=True, reload_dirs=reload_dirs, reload_excludes=excludes)
    watched = FileFilter(config)

    def reloads(rel: str) -> bool:
        path = Path(tmp_path, rel)
        return any(Path(d) in path.parents for d in config.reload_dirs) and watched(path)

    for rel in (
        "backend/main.py",
        "backend/app/services/market/market_service.py",
        "backend/backtest/sim/runner.py",
    ):
        assert reloads(rel), rel
    for rel in (
        "backend/backtest/results/l2_calib/score.py",
        "backend/backtest/data/x.py",
        "backend/algo/top_trade_rate_algo.py",
        "backend/agents/loop.py",
        "backend/tests/test_x.py",
        "research/notes/script.py",
        "backend/algo/logs/top_trade_rate_journal.csv",
    ):
        assert not reloads(rel), rel
