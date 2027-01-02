"""Where the repository's folders are. A module that reads or writes a file takes its location from
here, never by counting folders up from itself: moved one level down, it would quietly read no ``.env``
or write its recordings where nothing backs them up."""

import os
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
REPO = BACKEND.parent
ENV = REPO / ".env"
SERVER_LOGS = REPO / "logs"
ALGO = BACKEND / "algo"
ALGO_LOGS = ALGO / "logs"
# The owner's private algos, a git repository of their own. PRIVATE_ALGOS names another folder; empty = none
_private = os.environ.get("PRIVATE_ALGOS", str(ALGO / "private"))
PRIVATE_ALGOS = Path(_private).resolve() if _private else None
DATA = BACKEND / "backtest" / "data"
