"""``./start.sh stop`` remembers the algos it stopped; ``start`` names them and ``resume``
starts them again.

2026-12-02: a ``stop`` at 07:57 left all 16 algos down for 53 minutes. ``start`` / ``restart``
/ ``deploy`` never start algos (a stop can be deliberate) and nothing said they were down.

The backend is a stub HTTP server here and ``lsof`` a stub that knows no ports, so nothing
touches the real backend, its algos or its ports.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from utils import runtime

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
# Stops on SIGINT and removes its pid marker, as a real algo does (utils/run_logger.py).
ALGO = """
import os, signal, sys, time
signal.signal(signal.SIGINT, lambda *_: (os.remove(sys.argv[1]), sys.exit(0)))
print("up", flush=True)
time.sleep(60)
"""
BUSY = ALGO.replace("(os.remove(sys.argv[1]), sys.exit(0))", "None")  # hears it and stays


class Backend:
    """/health, /algos/ and POST /algos/{key}/start, answering as told."""

    def __init__(self, algos, start_codes):
        self.algos, self.start_codes, self.posts = algos, start_codes, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, data):
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/health":
                    self._send(200, {"ib_connected": True, "mode": "paper_trading"})
                else:
                    self._send(200, {"success": True, "data": outer.algos})

            def do_POST(self):
                key = self.path.split("/")[2]
                n = int(self.headers.get("Content-Length") or 0)
                outer.posts.append((key, json.loads(self.rfile.read(n) or b"{}")))
                self._send(outer.start_codes.get(key, 200), {})

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def project(tmp_path):
    shutil.copy(os.path.join(ROOT, "start.sh"), tmp_path / "start.sh")
    (tmp_path / "backend" / "algo" / "logs").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "lsof").write_text("#!/bin/bash\nexit 1\n")  # no server listens anywhere
    (bin_dir / "lsof").chmod(0o755)
    path = f"{bin_dir}:{os.environ['PATH']}"
    assert shutil.which("lsof", path=path) == str(bin_dir / "lsof")
    procs = []
    yield tmp_path, path, procs
    for p in procs:
        if p.poll() is None:
            p.kill()
        p.wait()


def run(project, backend, *args, **more_env):
    tmp, path, _ = project
    env = {**os.environ, "PATH": path, "BACKEND_URL": backend.url, "STOP_WAIT": "1", **more_env}
    return subprocess.run(
        ["bash", str(tmp / "start.sh"), *args], capture_output=True, text=True, timeout=60, env=env
    )


def algo_process(project, key, code=ALGO):
    tmp, _, procs = project
    marker = tmp / "backend" / "algo" / "logs" / f"{key}.pid"
    p = subprocess.Popen(
        [sys.executable, "-c", code, str(marker)], stdout=subprocess.PIPE, text=True
    )
    procs.append(p)
    assert p.stdout.readline() == "up\n"
    marker.write_text(str(p.pid))
    return p


ALGOS = [
    {
        "key": "top_trade_rate",
        "running": True,
        "configurable_sessions": ["RTH", "EXT", "OVERNIGHT"],
        "active_sessions": ["RTH", "EXT"],
    },
    {
        "key": "vwap_reversion",
        "running": True,
        "configurable_sessions": None,
        "active_sessions": ["RTH"],
    },
    {"key": "orb", "running": False, "configurable_sessions": None, "active_sessions": []},
]


def test_stop_saves_the_running_algos_with_their_sessions(project):
    backend = Backend(ALGOS, {})
    ttr, vwap = algo_process(project, "top_trade_rate"), algo_process(project, "vwap_reversion")
    out = run(project, backend, "stop")
    assert ttr.wait(10) == 0 and vwap.wait(10) == 0  # SIGINT: a clean stop, nothing flattened
    saved = (project[0] / "logs" / "stopped_algos.txt").read_text().splitlines()
    assert saved[0].startswith("# stopped 20")
    assert sorted(saved[1:]) == ["top_trade_rate RTH,EXT", "vwap_reversion"]  # orb wasn't running
    assert "./start.sh resume" in out.stdout


def test_stop_without_a_backend_still_saves_the_keys(project):
    backend = Backend(ALGOS, {})
    backend.server.shutdown()
    backend.server.server_close()
    algo_process(project, "top_trade_rate")
    run(project, backend, "stop")
    saved = (project[0] / "logs" / "stopped_algos.txt").read_text().splitlines()
    assert saved[1:] == ["top_trade_rate"]  # resume then starts it with its default sessions


def test_stop_waits_longer_than_an_algo_takes_to_finish_its_order(project):
    """An algo asked to stop finishes the order in progress first and needs the backend for it:
    stop ended the backend after 10 s, an order can take 25 (utils/runtime.py)."""
    script = (project[0] / "start.sh").read_text()
    waits = re.findall(r"ALGO_STOP_WAIT:-(\d+)", script)
    assert len(waits) == 1 and int(waits[0]) > runtime.ORDER_WORK_WAIT_S


def test_stop_names_an_algo_that_is_still_running(project):
    crashed = algo_process(project, "vwap_reversion", BUSY)
    crashed.kill()
    crashed.wait()  # its marker stays
    quick, slow = algo_process(project, "orb"), algo_process(project, "top_trade_rate", BUSY)
    out = run(project, Backend(ALGOS, {}), "stop", ALGO_STOP_WAIT="1")
    assert quick.wait(10) == 0 and slow.poll() is None
    assert "Still running after 1 s: top_trade_rate. Check their orders" in out.stdout
    assert out.stdout.index("Still running") < out.stdout.index("All services stopped.")


def test_start_names_the_stopped_algos(project):
    tmp = project[0]
    (tmp / "logs").mkdir()
    (tmp / "logs" / "stopped_algos.txt").write_text(
        "# stopped 2026-12-02 07:57:17\ntop_trade_rate RTH\norb\n"
    )
    script = (tmp / "start.sh").read_text()
    notice = script[
        script.index("stopped_notice() {") : script.index(
            "\n}\n", script.index("stopped_notice() {")
        )
        + 3
    ]
    out = subprocess.run(
        ["bash", "-c", f'STOPPED_ALGOS="{tmp}/logs/stopped_algos.txt"\n{notice}\nstopped_notice'],
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout
    assert (
        "NOT RUNNING: 2 algo(s) stopped by './start.sh stop' (2026-12-02 07:57:17): top_trade_rate orb"
        in out
    )
    assert "./start.sh resume" in out
    assert "\n    stopped_notice\n}" in script  # start() ends with it


def test_resume_starts_them_and_keeps_only_the_failures(project):
    tmp = project[0]
    (tmp / "logs").mkdir()
    saved = tmp / "logs" / "stopped_algos.txt"
    saved.write_text(
        "# stopped 2026-12-02 07:57:17\ntop_trade_rate RTH,EXT\nvwap_reversion\ngap_continuation\norb\n"
    )
    algos = [*ALGOS, {"key": "gap_continuation", "running": True}]
    # vwap starts; gap answers 400 but is running (started meanwhile); orb fails
    backend = Backend(algos, {"gap_continuation": 400, "orb": 400})
    out = run(project, backend, "resume")
    assert backend.posts == [
        ("top_trade_rate", {"sessions": ["RTH", "EXT"]}),
        ("vwap_reversion", {}),
        ("gap_continuation", {}),
        ("orb", {}),
    ]
    assert (
        "Started top_trade_rate (RTH,EXT)" in out.stdout
        and "gap_continuation is already running" in out.stdout
    )
    assert "FAILED to start orb (HTTP 400)" in out.stdout and out.returncode == 1
    assert saved.read_text().splitlines() == ["# stopped 2026-12-02 07:57:17", "orb"]
    backend.start_codes = {}
    out = run(project, backend, "resume")
    assert out.returncode == 0 and not saved.exists() and backend.posts[-1] == ("orb", {})
    assert "No algos to resume" in run(project, backend, "resume").stdout


def test_no_algos_running_writes_nothing(project):
    run(project, Backend(ALGOS, {}), "stop")
    assert not (project[0] / "logs" / "stopped_algos.txt").exists()


def test_restart_waits_for_the_backend_and_prints_its_health(project):
    """``restart`` returns once /health answers, and prints it, as ``deploy`` does: a check run
    right after it (12-05 07:52) found the port still closed."""
    tmp = project[0]
    bin_dir = tmp / "bin"
    for tool in ("uvicorn", "npm"):  # the servers' launchers: exit at once, start nothing
        (bin_dir / tool).write_text("#!/bin/bash\nexit 0\n")
        (bin_dir / tool).chmod(0o755)
    (tmp / ".venv" / "bin").mkdir(parents=True)
    (tmp / ".venv" / "bin" / "activate").write_text("")
    (tmp / "frontend").mkdir()
    backend = Backend([], {})
    out = run(project, backend, "restart")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "health: mode=paper_trading ib_connected=True" in out.stdout
