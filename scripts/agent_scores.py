#!/usr/bin/env python3
"""Did the trading agent's forecasts come true? Prints what is known so far (backend/agents/score.py).

Usage: scripts/agent_scores.py [--backend URL]

It first measures the forecasts that are over, as the agent's own process does after each close, so it
also works while the agent is stopped. Free, and read-only on the account: it asks the running backend
for daily prices. Without the backend it prints what was measured before.
"""

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend" / "algo")]

from agents import score  # noqa: E402
from agents.journal import Journal  # noqa: E402
from app.core.market_calendar import now_ny  # noqa: E402
from utils import BackendClient  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--backend", default="http://localhost:8000")
    args = parser.parse_args()
    journal, over = Journal(), score.last_day_over(now_ny())
    client = BackendClient(print, base_url=args.backend)
    try:
        await score.catch_up(journal, client, over)
    except RuntimeError as e:
        print(f"Nothing new measured: {e}.")
    finally:
        await client.aclose()
    print("\n".join(score.report(journal, over)))
    if lines := score.releases(journal):
        print("\n" + "\n".join(lines))


if __name__ == "__main__":
    asyncio.run(main())
