"""``./start.sh deploy-check``: refuses a pull that could delete git-ignored state.

Runs the real script against throwaway repositories (an origin, the checkout
the backend would run from, and a second clone that pushes). A whole ``deploy`` runs with
a ``start.sh`` whose restart is cut out: the real one stops what listens on the ports.
"""

import os
import shutil
import subprocess

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), "..", ".."))
ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
}

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repos(tmp_path):
    origin, here, other = tmp_path / "origin.git", tmp_path / "here", tmp_path / "other"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(other))
    (other / ".gitignore").write_text("data\n")
    (other / "app.py").write_text("x = 1\n")
    shutil.copy(os.path.join(ROOT, "start.sh"), other / "start.sh")
    git(other, "add", ".gitignore", "app.py", "start.sh")
    git(other, "commit", "-q", "-m", "init")
    git(other, "push", "-q", "origin", "main")
    git(tmp_path, "clone", "-q", str(origin), str(here))
    (here / "data").mkdir()
    (here / "data" / "bars.csv").write_text("recorded, can't be re-fetched\n")
    return here, other


def check(here):
    out = subprocess.run(
        ["bash", str(here / "start.sh"), "deploy-check"],
        cwd=here,
        env=ENV,
        capture_output=True,
        text=True,
    )
    return out.returncode, out.stdout + out.stderr


def test_up_to_date_and_safe_changes(repos):
    here, other = repos
    assert check(here) == (2, "Already up to date.\n")  # no private clone: not a word about one
    (other / "app.py").write_text("x = 2\n")
    git(other, "commit", "-qam", "change")
    git(other, "push", "-q", "origin", "main")
    code, out = check(here)
    assert code == 0 and "app.py" in out and "REFUSED" not in out
    assert git(here, "rev-parse", "HEAD") != git(here, "rev-parse", "origin/main")  # check only


def test_names_incoming_files_a_frozen_judge_lists(repos):
    here, other = repos
    frozen = here / "backend" / "backtest" / "results" / "after_close"
    frozen.mkdir(parents=True)
    (frozen / "frozen.md5").write_text(
        "# repo/start.sh is only named in a comment\n"
        "0123456789abcdef0123456789abcdef  repo/app.py\n"
        "0123456789abcdef0123456789abcdef  private/judge.py\n"
    )
    (other / "app.py").write_text("x = 2\n")
    (other / "start.sh").write_text((other / "start.sh").read_text() + "\n# touched\n")
    git(other, "commit", "-qam", "change a frozen file")
    git(other, "push", "-q", "origin", "main")
    code, out = check(here)
    assert code == 0  # informational: the deploy goes ahead
    assert "FROZEN: app.py is listed in frozen.md5" in out
    assert "FROZEN: start.sh" not in out  # a comment line doesn't count


def test_names_a_frozen_file_that_was_renamed(repos):
    """git lists a rename under the new name only (the folder plan renamed 287 files)."""
    here, other = repos
    frozen = here / "backend" / "backtest" / "results" / "after_close"
    frozen.mkdir(parents=True)
    (frozen / "frozen.md5").write_text("0123456789abcdef0123456789abcdef  repo/app.py\n")
    git(other, "mv", "app.py", "core.py")
    git(other, "commit", "-qm", "move a frozen file")
    git(other, "push", "-q", "origin", "main")
    code, out = check(here)
    assert code == 0
    assert "FROZEN: app.py is listed in frozen.md5" in out


def test_a_local_edit_blocks_a_pull_that_renames_the_file(repos):
    here, other = repos
    (here / "app.py").write_text("x = 1  # a local note\n")
    git(other, "mv", "app.py", "core.py")
    git(other, "commit", "-qm", "move it")
    git(other, "push", "-q", "origin", "main")
    code, out = check(here)
    assert code == 1
    assert "REFUSED: app.py has uncommitted changes and the pull changes it too." in out


def test_refuses_a_symlink_at_an_ignored_local_folder(repos):
    here, other = repos
    os.symlink("/somewhere/else", other / "data")
    git(other, "add", "-f", "data")
    git(other, "commit", "-q", "-m", "a worktree link slipped in")
    git(other, "push", "-q", "origin", "main")
    code, out = check(here)
    assert code == 1
    assert (
        "REFUSED: data is git-ignored here" in out and "REFUSED: data arrives as a symlink" in out
    )
    assert (here / "data" / "bars.csv").exists()  # nothing was pulled


def test_local_edits_block_only_when_the_pull_changes_the_same_file(repos):
    here, other = repos
    (here / "start.sh").write_text((here / "start.sh").read_text() + "\n# a local note\n")
    (other / "app.py").write_text("x = 2\n")
    git(other, "commit", "-qam", "change")
    git(other, "push", "-q", "origin", "main")
    code, out = check(here)
    assert code == 0, out
    assert "Kept: start.sh has uncommitted changes the pull doesn't touch." in out
    (here / "app.py").write_text("edited\n")
    code, out = check(here)
    assert code == 1
    assert "REFUSED: app.py has uncommitted changes and the pull changes it too." in out
    git(here, "checkout", "-q", "app.py")
    git(here, "add", "start.sh")
    code, out = check(here)
    assert code == 1 and "Staged changes" in out


def test_refuses_off_main_or_diverged(repos):
    here, _ = repos
    git(here, "commit", "-q", "--allow-empty", "-m", "local only")
    code, out = check(here)
    assert code == 1 and "not a fast-forward" in out
    git(here, "checkout", "-q", "-b", "feature")
    code, out = check(here)
    assert code == 1 and "Not on main (on feature)" in out


@pytest.fixture
def both(repos, tmp_path):
    """The same with private algos in a repository of their own, whose check passes while the public
    ``app.py`` and the private ``edge.py`` hold the same line."""
    here, other = repos
    script = (other / "start.sh").read_text()
    assert script.count("deploy_restart() {\n") == 1
    (other / "start.sh").write_text(
        script.replace("deploy_restart() {\n", "deploy_restart() {\n    echo RESTARTED; return\n")
    )
    (other / ".gitignore").write_text("data\nbackend/algo/private\n")
    (other / "scripts").mkdir()
    (other / "scripts" / "private_check.sh").write_text(
        'cmp "$(dirname "$0")/../app.py" "$PRIVATE_ALGOS/edge.py" && echo "tests passed"\n'
    )
    git(other, "add", "-A")
    git(other, "commit", "-qm", "a check, no restart")
    git(other, "push", "-q", "origin", "main")
    git(here, "pull", "-q")
    origin, theirs = tmp_path / "private.git", tmp_path / "private"
    mine = here / "backend" / "algo" / "private"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(theirs))
    change(theirs, "edge.py", "x = 1\n")
    git(tmp_path, "clone", "-q", str(origin), str(mine))
    return here, other, mine, theirs


def change(repo, name, text):
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-qm", f"{name}: {text.strip()}")
    git(repo, "push", "-q", "origin", "main")


def deploy(here):
    out = subprocess.run(
        ["bash", str(here / "start.sh"), "deploy"],
        cwd=here,
        env=ENV,
        capture_output=True,
        text=True,
    )
    for repo in (here, here / "backend" / "algo" / "private"):
        assert len(git(repo, "worktree", "list").splitlines()) == 1, "a worktree left behind"
    return out.returncode, out.stdout + out.stderr


def test_deploy_brings_both_repositories(both):
    here, other, mine, theirs = both
    assert deploy(here)[0] == 0 and "RESTARTED" not in deploy(here)[1], "nothing incoming"
    change(other, "app.py", "x = 2\n")
    change(theirs, "edge.py", "x = 2\n")
    code, out = deploy(here)
    assert code == 0 and "tests passed" in out and "RESTARTED" in out, out
    assert (here / "app.py").read_text() == (mine / "edge.py").read_text() == "x = 2\n"


def test_deploy_brings_a_private_change_alone(both):
    here, _, mine, theirs = both
    change(theirs, "notes.py", "y = 1\n")
    code, out = deploy(here)
    assert code == 0 and "RESTARTED" in out and (mine / "notes.py").exists(), out


@pytest.mark.parametrize("side", ["public", "private"])
def test_deploy_moves_neither_when_the_two_dont_fit(both, side):
    here, other, mine, theirs = both
    change(*((other, "app.py") if side == "public" else (theirs, "edge.py")), "x = 3\n")
    code, out = deploy(here)
    assert code == 1 and "REFUSED: the private algos' checks fail" in out, out
    assert "Not deployed." in out and "RESTARTED" not in out
    assert (here / "app.py").read_text() == (mine / "edge.py").read_text() == "x = 1\n"


def test_deploy_without_a_temporary_folder_touches_nothing(both, tmp_path, monkeypatch):
    here, _, mine, theirs = both
    change(theirs, "notes.py", "y = 1\n")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "mktemp").write_text("#!/bin/sh\nexit 1\n")
    (tmp_path / "bin" / "mktemp").chmod(0o755)
    monkeypatch.setitem(ENV, "PATH", f"{tmp_path / 'bin'}{os.pathsep}{ENV['PATH']}")
    code, out = deploy(here)
    assert code == 1 and "No temporary folder." in out and "RESTARTED" not in out, out
    assert (here / "app.py").exists() and (here / "data" / "bars.csv").exists()
    assert (mine / "edge.py").exists() and not (mine / "notes.py").exists()


def test_deploy_refuses_an_unsafe_private_pull(both):
    here, other, mine, theirs = both
    change(other, "app.py", "x = 2\n")
    change(theirs, "edge.py", "x = 2\n")
    (mine / "edge.py").write_text("x = 1  # tried by hand\n")
    code, out = deploy(here)
    assert code == 1 and "REFUSED: edge.py has uncommitted changes" in out, out
    git(mine, "checkout", "-q", "edge.py")
    git(mine, "checkout", "-q", "-b", "feature")
    code, out = deploy(here)
    assert code == 1 and "Private algos:\nNot on main (on feature)" in out, out
    assert (here / "app.py").read_text() == "x = 1\n", "the public one stays too"
