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
# A flatten's close can fail or go unfilled (outside RTH a marketable limit can miss the touch, a
# backend blip refuses it). The process used to exit after one try, leaving the position held and its
# stop already cancelled. It now closes again every FLATTEN_RETRY_S until a positions read shows
# nothing of its own held, for at most FLATTEN_DEADLINE_S, then says what is still held and puts a
# protective stop back on it (the algo's ``restore_stops``) before the process exits.
FLATTEN_RETRY_S = 10.0
FLATTEN_DEADLINE_S = 120.0
# Above an entry's 20 s wait for its fill plus the cancel of the rest; below restart_algos.py's 30 s.
ORDER_WORK_WAIT_S = 25.0


async def still_held(algo) -> dict[str, float] | None:
    """What the algo still holds of its own, ``{symbol: shares}``; None when the positions read
    failed. An algo without a share ledger (options) waits for its own closes in ``flatten_owned``:
    nothing to check here."""
    backend = getattr(algo, "backend", None)
    if backend is None or getattr(backend, "ledger", None) is None:
        return {}
    positions = await backend.positions_or_none()
    if positions is None:
        return None
    return {s: float(p.get("position") or 0) for s, p in backend.ledger.owned(positions).items()}


async def flatten_until_flat(algo, log: Callable[[str], None]) -> bool:
    """``algo.flatten_owned()``, again every FLATTEN_RETRY_S while its own positions are still
    held, until FLATTEN_DEADLINE_S; True once flat."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + FLATTEN_DEADLINE_S
    await algo.flatten_owned()
    while True:
        held = await still_held(algo)
        if held == {}:
            return True
        what = "unknown (positions unreadable)" if held is None else _shares(held)
        if loop.time() + FLATTEN_RETRY_S > deadline:
            log(
                f"flatten error: still holding {what} after {FLATTEN_DEADLINE_S:.0f} s of closes; "
                "check the account"
            )
            await _restore_stops(algo, held, log)
            return False
        await asyncio.sleep(FLATTEN_RETRY_S)
        log(f"flatten: still holding {what}; closing again")
        await algo.flatten_owned()


async def _restore_stops(algo, held: dict[str, float] | None, log: Callable[[str], None]) -> None:
    """The flatten cancelled each position's stop before closing it, and the process is about to
    exit: put a protective stop back on what is still held (``algo.restore_stops(held)``, the
    algo's own stop logic: ``{symbol: what protects it, or None}``), and say which have none."""
    if held is None:
        log("flatten error: positions unreadable, so no stop was put back: whatever is still held "
            "has none of this algo's stops; check the account")  # fmt: skip
        return
    restore = getattr(algo, "restore_stops", None)
    if restore is None:
        log(f"flatten error: no stop put back on {_shares(held)} (this algo has no stop logic to "
            "restore); check the account")  # fmt: skip
        return
    try:
        got = await restore(held)
    except Exception as e:
        log(f"flatten error: putting stops back failed ({e}); check the account")
        got = {}
    for symbol in sorted(held):
        if got.get(symbol):
            log(f"flatten: [{symbol}] {got[symbol]} put back; the position stays protected")
        else:
            log(f"flatten error: [{symbol}] no stop could be put back; check the account")


def _shares(held: dict[str, float]) -> str:
    return ", ".join(f"{s} {q:g}" for s, q in sorted(held.items()))


async def finish_orders(algo, log: Callable[[str], None]) -> None:
    """Wait (at most ORDER_WORK_WAIT_S) until the algo's client has no order work in progress
    (``client.order_work``): cancelled in between, a fill would reach no ledger and a stop being
    replaced would be gone. Returns with nothing awaited since the last look, so none can start."""
    backend = getattr(algo, "backend", None)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ORDER_WORK_WAIT_S
    said = False
    while getattr(backend, "orders_in_progress", 0):
        if loop.time() >= deadline:
            log(f"stop error: an order is still in progress after {ORDER_WORK_WAIT_S:.0f} s; "
                "stopping anyway, check the account")  # fmt: skip
            return
        if not said:
            log("stopping once the order in progress is done")
            said = True
        await asyncio.sleep(0.02)


def run_algo(algo, log: Callable[[str], None]) -> None:
    """Shared ``main()`` for the algos: run ``algo.run()`` until stopped.

    On FLATTEN_SIGNAL the run loop is cancelled, then ``algo.flatten_owned()``
    closes only the positions this algo holds (never close-all: other algos
    share the account), again while they are still held (``flatten_until_flat``),
    then the process exits. ``algo.close()`` always runs.

    Neither stop cuts an order sequence in half: the loop is cancelled once ``finish_orders``
    finds none in progress. A second SIGINT / SIGTERM cancels at once.
    """

    async def runner() -> None:
        loop = asyncio.get_running_loop()
        flatten = asyncio.Event()
        stop = asyncio.Event()
        task = asyncio.create_task(algo.run())

        def on_stop() -> None:
            if stop.is_set():
                task.cancel()
            stop.set()

        loop.add_signal_handler(FLATTEN_SIGNAL, flatten.set)
        loop.add_signal_handler(signal.SIGTERM, on_stop)
        # Handled here, not left to Python's KeyboardInterrupt: a process
        # started with SIGINT ignored (`cmd &` from a script) never gets that
        # handler, and the dashboard's Stop would do nothing.
        loop.add_signal_handler(signal.SIGINT, on_stop)
        waiter = asyncio.create_task(flatten.wait())
        stopper = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait(
                {task, waiter, stopper}, return_when=asyncio.FIRST_COMPLETED
            )
            if task not in done:
                await finish_orders(algo, log)
            if waiter in done:
                log("flatten requested: stopping and closing this algo's positions")
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                if await flatten_until_flat(algo, log):
                    log("flatten finished; stopping")
            else:
                if stopper in done:
                    task.cancel()
                try:
                    await task  # surfaces a crash
                except asyncio.CancelledError:
                    log("stopping (terminated)")
        finally:
            waiter.cancel()
            stopper.cancel()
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
