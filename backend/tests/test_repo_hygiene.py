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

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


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
def test_local_state_folders_are_ignored_even_as_links():
    """The rules must match these paths as files or links, not only as
    directories: a trailing slash (``data/``) lets a symlink through."""
    for path in ("backend/backtest/data", "backend/backtest/results", "backend/algo/logs"):
        ok = subprocess.run(
            ["git", "-C", ROOT, "check-ignore", "-q", "--no-index", path]
        ).returncode
        assert ok == 0, f"{path} is not ignored as a file/link"
