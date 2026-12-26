"""Shared plumbing for the standalone trading algos (``backend/algo/*_algo.py``).

Only real trading algos live in ``backend/algo/``; everything they share, and
the non-trading tools, live here:

  * ``client``       — ``BackendClient``, the async HTTP wrapper for the
                       backend's REST API (log-and-return-None on failure)
  * ``ledger``       — ``OwnershipLedger``: the shares each algo opened itself
  * ``day_state``    — ``DayState``: once-a-day limits that survive a restart
  * ``runtime``      — ``run_algo`` (every algo's ``main()``, stop / flatten
                       signals) and ``make_logger``
  * ``market_hours`` — the session calendar shared with the backend and
                       ``order_flags`` (session-routed limit fields)
  * ``indicators``   — ``ema`` / ``rsi`` / ``book_imbalance``
  * ``fills``        — ``realized_today``: today's realized P&L from fills
  * ``run_logger``   — per-run log files, pid markers, journals (``logs/``)
  * ``book_recorder``— non-trading tool: records Level 2 books for backtests

The common names are re-exported here, so an algo needs one import:
``from utils import BackendClient, make_logger, run_algo, ...``. Patch a name
in the module that defines it (e.g. ``utils.ledger.OWNED_SETTLE_SECONDS``),
not here.

Strategy logic, session gating and position management stay in each algo —
only mechanics live here.
"""

import os
import sys

# app.core (clock, session calendar) is pure Python shared with the backend.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# isort: split
from app.core.costs import breakeven_stop, commission, half_spread
from app.core.order_tags import algo_key, algo_ref
from utils.client import BACKEND_URL, DEAD_ORDER_STATES, BackendClient, is_trail, order_work
from utils.indicators import book_imbalance, ema, rsi
from utils.ledger import OwnershipLedger
from utils.market_hours import (
    NY,
    clock,
    close_shifted,
    is_rth,
    is_trading_day,
    now_ny,
    order_flags,
    overnight_venue,
    session,
    session_end,
)
from utils.runtime import FLATTEN_SIGNAL, make_logger, run_algo

__all__ = [
    "BACKEND_URL",
    "DEAD_ORDER_STATES",
    "FLATTEN_SIGNAL",
    "NY",
    "BackendClient",
    "OwnershipLedger",
    "algo_key",
    "algo_ref",
    "book_imbalance",
    "breakeven_stop",
    "clock",
    "close_shifted",
    "commission",
    "ema",
    "half_spread",
    "is_rth",
    "is_trading_day",
    "is_trail",
    "make_logger",
    "now_ny",
    "order_flags",
    "order_work",
    "overnight_venue",
    "rsi",
    "run_algo",
    "session",
    "session_end",
]
