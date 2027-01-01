"""app/core/code_age.py: the project files a running algo imported that changed after it started."""

import os

from app.core import code_age
from app.services.algos import algo_service as svc


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return str(path)


def _project(tmp_path):
    algo, backend = tmp_path / "backend" / "algo", tmp_path / "backend"
    _write(
        algo / "x_algo.py",
        "import json\nfrom utils import run\n\ndef f():\n    from utils.lazy import g\n",
    )
    _write(
        algo / "utils" / "__init__.py",
        "from utils.client import C\nfrom app.core.routing import v\n",
    )
    _write(algo / "utils" / "client.py", "from . import helpers\n")
    _write(algo / "utils" / "helpers.py")
    _write(algo / "utils" / "lazy.py")
    _write(algo / "utils" / "unused.py")
    _write(backend / "app" / "__init__.py")
    _write(backend / "app" / "core" / "__init__.py")
    _write(backend / "app" / "core" / "routing.py", "from app.core import clock\n")
    _write(backend / "app" / "core" / "clock.py")
    _write(backend / "app" / "core" / "ib_connection.py")
    return str(algo), str(backend)


def test_import_closure_follows_project_imports_only(tmp_path):
    algo, backend = _project(tmp_path)
    files = code_age.import_closure(os.path.join(algo, "x_algo.py"), [algo, backend])
    names = sorted(os.path.relpath(f, tmp_path) for f in files)
    assert names == [
        "backend/algo/utils/__init__.py",
        "backend/algo/utils/client.py",
        "backend/algo/utils/helpers.py",  # relative import
        "backend/algo/utils/lazy.py",  # imported inside a function
        "backend/algo/x_algo.py",
        "backend/app/__init__.py",
        "backend/app/core/__init__.py",
        "backend/app/core/clock.py",  # through routing
        "backend/app/core/routing.py",
    ]  # not utils/unused.py, not ib_connection.py, not json


def test_changed_since_lists_files_modified_after_the_start(tmp_path):
    algo, backend = _project(tmp_path)
    files = code_age.import_closure(os.path.join(algo, "x_algo.py"), [algo, backend])
    start = 1_000_000.0
    for f in files:
        os.utime(f, (start - 60, start - 60))
    routing = os.path.join(backend, "app", "core", "routing.py")
    os.utime(routing, (start + 300, start + 300))  # a deploy after the start
    os.utime(
        os.path.join(backend, "app", "core", "ib_connection.py"), (start + 300,) * 2
    )  # not imported
    assert code_age.changed_since(files, start, str(tmp_path)) == ["backend/app/core/routing.py"]
    assert code_age.changed_since(files, start + 400, str(tmp_path)) == []


def test_ps_elapsed_time_parses():
    assert code_age._seconds("05:07") == 307
    assert code_age._seconds("15:59:02") == 15 * 3600 + 59 * 60 + 2
    assert code_age._seconds("2-01:00:00") == 2 * 86400 + 3600


def test_started_at_reads_live_processes_only():
    import subprocess
    import time

    done = subprocess.Popen(["true"])
    done.wait()  # a pid that has exited
    started = code_age.started_at([os.getpid(), done.pid])
    assert list(started) == [os.getpid()]
    assert time.time() - 3600 < started[os.getpid()] <= time.time() + 1


def test_algo_code_stale(tmp_path, monkeypatch):
    algo, backend = _project(tmp_path)
    monkeypatch.setattr(svc, "ALGO_DIR", algo)
    monkeypatch.setattr(svc, "REPO_ROOT", str(tmp_path))
    entry = {"script": "x_algo.py"}
    assert svc.AlgoService.code_stale(entry, None) is None  # not running
    routing = os.path.join(backend, "app", "core", "routing.py")
    for f in code_age.import_closure(os.path.join(algo, "x_algo.py"), [algo, backend]):
        os.utime(f, (1000.0, 1000.0))
    os.utime(routing, (5000.0, 5000.0))
    assert svc.AlgoService.code_stale(entry, 2000.0) == ["backend/app/core/routing.py"]
