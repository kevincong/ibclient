"""Backtesting for the trading algos.

The algos are HTTP clients of the backend, so a backtest runs the *unmodified*
algo code against a simulated backend (``server.SimBackend``) on simulated
time (``vclock``). Market data is real 1-minute bars; the per-second quotes
and the Level 2 book inside each bar are modelled (``synth``). See README.md.
"""

import os
import sys

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _path in (BACKEND_DIR, os.path.join(BACKEND_DIR, "algo")):  # app.*, the algo modules
    if _path not in sys.path:
        sys.path.insert(0, _path)

DATA_DIR = os.path.join(BACKEND_DIR, "backtest", "data")
RESULTS_DIR = os.path.join(BACKEND_DIR, "backtest", "results")
