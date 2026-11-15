"""Simulated time: an asyncio event loop whose clock jumps to the next timer.

``asyncio.sleep(60)`` returns at once and the loop's time is 60 s later, so an
algo's polling loops replay a trading day in seconds. The loop's time is the
simulated epoch time, which ``app.core.clock`` is pointed at, so ``now_ny()``
and the algos' cooldowns follow it.

Only timers advance time, so nothing in a backtest may wait on real I/O (the
simulated backend is called in-process).
"""

import asyncio
import math
from collections.abc import Coroutine

from app.core import clock


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self, start: float) -> None:
        super().__init__()
        self._now = start
        self._clock_resolution = 1e-6
        wait = self._selector.select

        def select(timeout: float | None = None):
            # The loop is about to sleep until its next timer is due: move
            # the clock there instead. (No timer at all means it is waiting
            # on something real, e.g. a thread; let it.)
            if timeout is None:
                return wait(None)
            if timeout > 0:
                # Epoch seconds leave ~2e-7 s of float precision: round up so
                # the clock always reaches the timer it is jumping to.
                self._now = math.nextafter(self._now + timeout, math.inf)
            return wait(0)

        self._selector.select = select

    def time(self) -> float:
        return self._now


def run(main: Coroutine, start: float):
    """Run ``main`` on simulated time starting at epoch ``start``."""
    loop = VirtualLoop(start)
    clock.use(loop.time)
    try:
        with asyncio.Runner(loop_factory=lambda: loop) as runner:
            return runner.run(main)
    finally:
        clock.use(None)
