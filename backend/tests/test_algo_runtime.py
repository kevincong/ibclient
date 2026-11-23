"""run_algo stops on SIGINT even when the process started with SIGINT ignored.

A job started with ``&`` from a script inherits SIGINT ignored, so Python
never installs its KeyboardInterrupt handler, and the dashboard's Stop
(SIGINT) did nothing: ORB, launched that way on 2026-11-18, ignored it on
11-23 and needed a SIGTERM.
"""

import os
import signal
import subprocess
import sys
import time

ALGO_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "algo"))
SCRIPT = """
import asyncio, sys
sys.path.insert(0, {algo_dir!r})
from utils.runtime import run_algo

class Algo:
    async def run(self):
        print("running", flush=True)
        while True:
            await asyncio.sleep(0.05)
    async def flatten_owned(self):
        print("flattened", flush=True)
    async def close(self):
        print("closed", flush=True)

run_algo(Algo(), lambda msg: print(msg, flush=True))
"""


def _ignore_sigint():
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # what `cmd &` in a script does


def test_sigint_stops_an_algo_started_with_sigint_ignored(tmp_path):
    script = tmp_path / "algo.py"
    script.write_text(SCRIPT.format(algo_dir=ALGO_DIR))
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        text=True,
        preexec_fn=_ignore_sigint,
    )
    try:
        assert proc.stdout.readline().strip() == "running"
        time.sleep(0.2)  # let the handlers be installed
        proc.send_signal(signal.SIGINT)
        out, _ = proc.communicate(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0
    lines = out.split()
    assert "closed" in lines and "flattened" not in lines  # a stop, never a flatten
