"""``./start.sh start`` writes the servers' output to ``logs/``, not to its caller.

Runs the real script in a throwaway project whose ``uvicorn`` and ``npm`` are
stubs. Never calls ``stop``: it also kills whatever listens on 8000 / 5173,
which on a dev machine is the real backend.
"""

import contextlib
import os
import shutil
import signal
import subprocess
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
STUB = '#!/bin/bash\necho "stub {name} $*"\necho "stub {name} error" >&2\nexec sleep 30\n'


def _project(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("uvicorn", "npm"):
        (bin_dir / name).write_text(STUB.format(name=name))
        (bin_dir / name).chmod(0o755)
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "activate").write_text(f'PATH="{bin_dir}:$PATH"\n')
    (tmp_path / "frontend").mkdir()
    shutil.copy(os.path.join(ROOT, "start.sh"), tmp_path / "start.sh")
    return tmp_path


def _start(project):
    # capture_output is the point: with the servers holding the caller's
    # stdout, this would block until they exit (30 s) and time out.
    out = subprocess.run(
        ["bash", str(project / "start.sh"), "start"], capture_output=True, text=True, timeout=10
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


def _wait_for(path, text):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if path.exists() and text in path.read_text():
            return True
        time.sleep(0.05)
    return False


def _kill(project):
    for pid in (project / ".pids").read_text().split():
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pid), signal.SIGTERM)
    (project / ".pids").unlink()


def test_server_output_goes_to_log_files_and_the_previous_one_is_kept(tmp_path):
    project = _project(tmp_path)
    try:
        stdout = _start(project)
        assert "log: logs/backend.log" in stdout and "stub" not in stdout
        backend, frontend = project / "logs" / "backend.log", project / "logs" / "frontend.log"
        assert _wait_for(backend, "stub uvicorn main:app --app-dir backend")
        assert _wait_for(backend, "stub uvicorn error")  # stderr too
        assert _wait_for(frontend, "stub npm run dev")
        assert backend.read_text().startswith("--- started ")
    finally:
        _kill(project)
    try:
        _start(project)
        assert "stub uvicorn main:app" in (project / "logs" / "backend.prev.log").read_text()
        assert _wait_for(project / "logs" / "backend.log", "stub uvicorn main:app")
    finally:
        _kill(project)


def test_logs_folder_is_git_ignored():
    for path in ("logs", "logs/backend.log"):  # the folder itself too: a link there is ignored
        out = subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=ROOT)
        assert out.returncode == 0, path


def test_deploy_restarts_with_the_pulled_start_sh_when_it_changed(tmp_path):
    """12-02: a deploy pulled #269's start.sh but restarted the servers with the functions
    the old shell had already read, so the new reload settings waited for a second restart.
    When the pull changes start.sh, deploy hands the restart to the new script. A stub
    ``lsof`` keeps the old script's ``stop`` harmless (it kills whatever listens on 8000)
    and records it if it ever runs; uvicorn / npm / curl are stubbed too."""

    def git(cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)

    origin, project, other = tmp_path / "origin.git", tmp_path / "project", tmp_path / "other"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(project))
    git(project, "checkout", "-q", "-b", "main")
    shutil.copy(os.path.join(ROOT, "start.sh"), project / "start.sh")
    for c in (("config", "user.email", "t@t"), ("config", "user.name", "t")):
        git(project, *c)
    git(project, "add", "start.sh")
    git(project, "commit", "-q", "-m", "v1")
    git(project, "push", "-q", "origin", "main")

    git(tmp_path, "clone", "-q", "-b", "main", str(origin), str(other))
    for c in (("config", "user.email", "t@t"), ("config", "user.name", "t")):
        git(other, *c)
    (other / "start.sh").write_text('#!/bin/bash\necho "NEW start.sh $1"\n')
    git(other, "commit", "-q", "-am", "v2")
    git(other, "push", "-q", "origin", "main")

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    marker = tmp_path / "lsof_called"
    (stubs / "lsof").write_text(f'#!/bin/bash\ntouch "{marker}"\n')
    for name in (
        "uvicorn",
        "npm",
        "curl",
    ):  # on a regression the old script starts servers: stub them
        (stubs / name).write_text("#!/bin/bash\nexit 0\n")
    for f in stubs.iterdir():
        f.chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}
    out = subprocess.run(
        ["bash", str(project / "start.sh"), "deploy"],
        capture_output=True, text=True, timeout=30, env=env,
    )  # fmt: skip
    assert "start.sh changed: restarting with the new one." in out.stdout, out.stdout + out.stderr
    assert "NEW start.sh deploy-restart" in out.stdout
    assert "Stopping all services" not in out.stdout and not marker.exists()
