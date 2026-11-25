"""``./start.sh stop`` returns only once the servers' ports are free.

2026-11-25: a deploy started the new backend one second after killing the old
one, which still held port 8000; it died with "Address already in use" and no
backend ran until someone restarted it by hand.

``stop`` kills whatever listens on 8000 / 5173, which on a dev machine is the
real backend, so ``lsof`` is a stub here that knows only the test's own
processes.
"""

import os
import shutil
import subprocess
import sys
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
LSOF = """#!/bin/bash
case "$*" in *tcp:8000*) ;; *) exit 1 ;; esac
pid=$(cat "{pidfile}")
kill -0 "$pid" 2>/dev/null && ps -o stat= -p "$pid" | grep -qv Z && echo "$pid"
"""
SLOW = """
import signal, sys, time
signal.signal(signal.SIGTERM, {handler})
print("up", flush=True)
time.sleep(60)
"""


def _stop(tmp_path, handler, wait):
    """Run ``stop`` with a server on "port 8000" that reacts to SIGTERM as told."""
    server = subprocess.Popen(
        [sys.executable, "-c", SLOW.format(handler=handler)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert server.stdout.readline() == "up\n"
        (tmp_path / "pid").write_text(str(server.pid))
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "lsof").write_text(LSOF.format(pidfile=tmp_path / "pid"))
        (bin_dir / "lsof").chmod(0o755)
        path = f"{bin_dir}:{os.environ['PATH']}"
        assert shutil.which("lsof", path=path) == str(bin_dir / "lsof")  # never the real ports
        shutil.copy(os.path.join(ROOT, "start.sh"), tmp_path / "start.sh")
        began = time.monotonic()
        out = subprocess.run(
            ["bash", str(tmp_path / "start.sh"), "stop"],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "PATH": path, "STOP_WAIT": str(wait)},
        )
        return server, out.stdout, time.monotonic() - began
    finally:
        if server.poll() is None:
            server.kill()
        server.wait()


def test_stop_waits_for_a_server_that_is_finishing_its_requests(tmp_path):
    handler = "lambda *_: (time.sleep(2), sys.exit(0))"
    server, out, took = _stop(tmp_path, handler, wait=10)
    assert "All services stopped." in out and "force-killing" not in out
    assert took >= 2 and server.returncode == 0  # it exited by itself, before stop returned


def test_stop_force_kills_a_server_that_never_exits(tmp_path):
    server, out, _ = _stop(tmp_path, "signal.SIG_IGN", wait=1)
    assert "Port 8000 still in use after 1 s; force-killing" in out
    assert server.returncode == -9
