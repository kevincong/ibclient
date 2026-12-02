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
