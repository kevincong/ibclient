"""Where orders in the overnight session go.

IBKR's own overnight venue is ``OVERNIGHT`` (20:00-03:50 ET, overnight trading permission
needed), and that is the default. ``IB_OVERNIGHT_VENUE`` (environment or the repo-root .env)
switches it to ``SMART`` without a code change, for the exchanges' 23x5 hours from
2026-12-06 (Nasdaq / NYSE Arca overnight session 21:00-04:00 ET) in case IBKR routes the
overnight session through SMART and refuses orders sent to ``OVERNIGHT``. Read once at
import: restart the backend and the algos after changing it.
"""

import os
from pathlib import Path

VENUES = ("OVERNIGHT", "SMART")


def _venue() -> str:
    value = os.environ.get("IB_OVERNIGHT_VENUE")
    if not value:
        env = Path(__file__).resolve().parents[3] / ".env"
        try:
            for line in env.read_text().splitlines():
                key, _, val = line.partition("=")
                if key.strip() == "IB_OVERNIGHT_VENUE":
                    value = val.split("#")[0].strip().strip("\"'")
        except OSError:
            pass
    value = (value or "OVERNIGHT").upper()
    if value not in VENUES:
        raise ValueError(f"IB_OVERNIGHT_VENUE must be one of {VENUES}, not {value!r}")
    return value


OVERNIGHT_VENUE = _venue()
