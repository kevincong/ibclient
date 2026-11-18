---
description: One strategy-research iteration for the ibclient trading platform, paced by the market clock (run with /loop 1h /ibclient-research)
---

Strategy-research iteration for the ibclient trading platform.

Goal: test one well-founded idea for improving the platform's net profitability, and report what you measured. "Nothing passed" and "nothing left to test on this data" are valid outcomes. Don't force a PR.

Market clock and data first. Read `/health` (`session`, `ny_time`, `market_data`) and let the market calendar (holidays, early closes) decide what this run is for:
- **Nights, weekends and holidays: new ideas.** Backtest on the data we have; nothing needs IB. Hourly runs over the same data invite overfitting, so each idea must stand on its own basis, the final holdout stays untouched, and when the well-founded ideas run out, say so and stop rather than mining for one.
- **Regular hours: validate with live data.** Forward-test a candidate on paper, compare simulated with real fills, or record order books. Live evidence builds over days, so start a forward test once and let later runs watch it; don't start and stop algos every hour. Don't collide with what's already running (same algo key, or more than IB's 3 depth lines). Don't fetch history: the live algos need IB's request pacing.
- **First run after the close on a trading day: collect.** Today's bars are complete, and today's scanner list can only be saved today. Fetch both read-only with `python -m backtest fetch` (scanner names plus the symbols the research log keeps current), then research on the grown data.
- **Check data availability before fetching or forward-testing.** If the backend is down or `market_data` says quotes, historical data or the scanner are blocked (a competing IBKR login), don't fetch or start a test; say what was missed. A later run can backfill bars, but a lost scanner day stays lost. Avoid IB's nightly reset around midnight ET.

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
- **Decide with judgment, and say why.** Ship only what is profitable out of sample after fees, beats the baseline, holds across neighbouring parameter values and rests on enough trades. A change that only loses less must be labelled that way. If several iterations in a row find nothing, say so and suggest pausing rather than keep searching.
- **Ship:** branch from main, update the algo, its tests and docs, run pytest and ruff, and open a PR with the evidence and its limitations. Use measured numbers only. Record the outcome in the research log either way.

Paper trading is allowed when it helps, e.g. forward-testing a candidate or checking the simulator against real fills:
- You may place paper orders and start or stop algos, after confirming, right before acting, that `/health` reports `paper_trading` and the account is a paper one (`DU…`). If you can't confirm both, don't act.
- Leave positions protected and report what you did.

Hard limits:
- Nothing on a live account: no orders, no algo starts.
- Restart the backend only to pick up a merged PR: pull main first, then `./start.sh restart`, and check `/health` afterwards.
- Never write into backend/algo/logs/.
- Don't merge PRs.
