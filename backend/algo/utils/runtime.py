"""Process plumbing every algo shares: the ``main()`` runner with its stop /
flatten signals, and the console + per-run file logger."""

import asyncio
import contextlib
import signal
import sys
from collections.abc import Callable

from utils import run_logger
from utils.market_hours import now_ny

# Process signals an algo understands (sent by the backend's /algos endpoints
# or by hand with `kill`):
#   SIGINT / Ctrl+C, SIGTERM -> stop; positions keep their broker stops and a
#                               later run adopts them
#   SIGUSR1                  -> close this algo's own positions, then stop
FLATTEN_SIGNAL = signal.SIGUSR1


def run_algo(algo, log: Callable[[str], None]) -> None:
    """Shared ``main()`` for the algos: run ``algo.run()`` until stopped.

    On FLATTEN_SIGNAL the run loop is cancelled, then ``algo.flatten_owned()``
    closes only the positions this algo holds (never close-all: other algos
    share the account), then the process exits. ``algo.close()`` always runs.
    """

    async def runner() -> None:
        loop = asyncio.get_running_loop()
        flatten = asyncio.Event()
        task = asyncio.create_task(algo.run())
        loop.add_signal_handler(FLATTEN_SIGNAL, flatten.set)
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        # Handled here, not left to Python's KeyboardInterrupt: a process
        # started with SIGINT ignored (`cmd &` from a script) never gets that
        # handler, and the dashboard's Stop would do nothing.
        loop.add_signal_handler(signal.SIGINT, task.cancel)
        waiter = asyncio.create_task(flatten.wait())
        try:
            done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if waiter in done:
                log("flatten requested: stopping and closing this algo's positions")
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                await algo.flatten_owned()
                log("flatten finished; stopping")
            elif not task.cancelled():
                task.result()  # surface a crash
            else:
                log("stopping (terminated)")
        finally:
            waiter.cancel()
            await algo.close()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        log("stopping (keyboard interrupt)")


def make_logger(name: str, time_fmt: str = "%H:%M:%S") -> Callable[[str], None]:
    """Logger that prints and appends to this run's ``backend/algo/logs`` file. The file (and
    the pid marker) only when the caller is the script this process runs; a module imported
    by another process prints only (``run_logger.register``)."""
    run_logger.register(name, sys._getframe(1).f_globals.get("__name__"))

    def log(msg: str) -> None:
        line = f"[{now_ny().strftime(time_fmt)}] {msg}"
        print(line, flush=True)
        run_logger.write_line(name, line)

    return log
