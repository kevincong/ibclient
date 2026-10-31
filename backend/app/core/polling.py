import asyncio
from typing import Callable

DEFAULT_POLL = 0.1


async def poll_until(done: Callable[[], bool], timeout: float,
                     interval: float = DEFAULT_POLL) -> bool:
    """Poll ``done()`` until it is true or ``timeout`` elapses; returns whether
    it became true. Checks once before sleeping so already-satisfied
    conditions (e.g. a warm market-data subscription) return immediately."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if done():
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(interval)
