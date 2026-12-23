"""The process clock.

Everything that asks "what time is it" goes through here — the session
calendar's ``now_ny``, the algos' cooldowns and caches — so a backtest can
replace the wall clock with simulated time (``backtest.vclock``). Live, it is
just ``time.time`` / ``time.monotonic``.
"""

import time as _time
from collections.abc import Callable
from datetime import datetime, tzinfo

_source: Callable[[], float] | None = None  # simulated epoch seconds; None: real time


def use(source: Callable[[], float] | None) -> None:
    """Read time from ``source`` (epoch seconds); None restores the real clock."""
    global _source
    _source = source


def simulated() -> bool:
    """True in a backtest, where only timers move time (``backtest.vclock``)."""
    return _source is not None


def time() -> float:
    return _source() if _source else _time.time()


def monotonic() -> float:
    return _source() if _source else _time.monotonic()


def now(tz: tzinfo) -> datetime:
    return datetime.fromtimestamp(time(), tz)
