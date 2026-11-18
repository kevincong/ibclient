---
description: One strategy-research iteration for the ibclient trading platform (run with /loop 1h /ibclient-research)
---

Strategy-research iteration for the ibclient trading platform.

Goal: test one well-founded idea for improving the platform's net profitability, and report what you measured. "Nothing passed" is a valid outcome. Don't force a PR, but don't waste the hour either: when no new idea is worth testing on the data we have, do the work that makes the next test possible or more trustworthy, such as collecting more data, checking the simulator against real fills or recorded books, re-validating what the algos run today, or forward-testing a candidate on paper.

How to work:
- **Start from what's known.** Read the strategy research log in memory and earlier results so nothing is retested. If an earlier backtest has finished since the last report, record it first. If the previous iteration is still running, or the token budget is low, skip.
- **Pick one idea and state it up front:** the hypothesis, its basis (research or the algos' own journals) and the effect you expect. New algos are welcome, but don't duplicate an idea: if it overlaps an existing algo (same signal, edge or style), change that algo instead. If the idea needs data we don't have, fetch it read-only or pick another idea.
- **Test honestly.**
  - Use `python -m backtest` against the unchanged baseline.
  - Use a fixed chronological split: tune on the earlier part only, and judge on the later part.
  - Every iteration reuses that later part, so keep the most recent stretch of data as a final holdout. Look at it only to confirm a change you're about to ship.
  - Count fees, and sweep sim.edge for book-driven entries.
  - Watch for look-ahead, such as a universe picked from a later scanner list.
  - Keep runs a reasonable size, and save full output to a file.
- **Decide with judgment, and say why.** Ship only what is profitable out of sample after fees, beats the baseline, holds across neighbouring parameter values and rests on enough trades. A change that only loses less must be labelled that way. If several iterations in a row find nothing on the same data, say so and switch to that groundwork instead of mining the data further.
- **Ship:** branch from main, update the algo, its tests and docs, run pytest and ruff, and open a PR with the evidence and its limitations. Use measured numbers only. Record the outcome in the research log either way.

Paper trading is allowed when it helps, e.g. forward-testing a candidate or checking the simulator against real fills:
- You may place paper orders and start or stop algos, after confirming, right before acting, that `/health` reports `paper_trading` and the account is a paper one (`DU…`). If you can't confirm both, don't act.
- Leave positions protected and report what you did.

Hard limits:
- Nothing on a live account: no orders, no algo starts.
- Restart the backend only to pick up a merged PR: pull main first, then `./start.sh restart`, and check `/health` afterwards.
- Never write into backend/algo/logs/.
- Don't merge PRs.
