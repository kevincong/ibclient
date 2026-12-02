---
description: One iteration of the ibclient trading platform's self-improving research and engineering process (run with /loop 1h /ibclient-research)
---

One iteration of the ibclient platform's research and engineering process.

Goal: raise the platform's risk-adjusted net profitability over time, and make the process that does so better each time it runs. Every iteration produces something durable: a measured result, a better tool or dataset, a fix, or a sharper backlog. Only skip when the previous iteration is still running.

## The state the process keeps

Keep it in memory, and read it first every time:
- **Research log:** every hypothesis tested, with the pre-registered decision rule, the outcome and where the output is saved. It also holds the running count of variants tried per dataset, which tells you how much to discount the next "pass".
- **Strategy register:** each algo's lifecycle stage, its evidence, and the expectation it is held to (trades per day, net per trade, drawdown).
- **Backlog:** candidate work items, each with expected value, cost and what it unblocks. Update it as you learn, and pick from it.

## Lifecycle of a strategy

Each stage has a gate. Promote only through the gate, and demote when the evidence says so.
1. **Idea.** Grounded in research or the platform's own journals. It doesn't duplicate an existing algo's signal or style; if it overlaps, it is an improvement to that algo.
2. **Backtest.** Pre-register the metric, the split and the pass rule before looking. Tune on the earlier part and judge on the later part. Keep the latest stretch as a holdout, used once, to confirm a change about to ship. Count fees and realistic fills, sweep `sim.edge` for book-driven entries, and check for look-ahead and data quirks. The pass rule: profitable out of sample after fees, better than the baseline (including simply holding the asset), stable across neighbouring parameter values, and enough trades.
   For a change to an algo that already runs (a new configuration, or a new method from new research), the bar is relative: the challenger must consistently beat the shipped configuration on the same data and costs, even if its absolute result is still negative. Consistently means better in both the tune and the judge part, stable across neighbouring values, and not carried by one trade or one year. Each algo's code always holds the best configuration found so far.
   When ideas are explored live with the user, every look at the same data counts as variants; after the first promising look, freeze a judge on data nobody has seen instead of answering each new variant in-sample.
3. **Paper forward test.** Run on paper with its backtest expectation written down. Compare the real fills with the simulator on the same days. Promote only when results stay within the expectation's range over enough trades.
4. **Running.** Monitor it against its expectation. When reality leaves the range, find out why: the market, the simulator or a bug.
5. **Retired.** Stopped when the evidence says it has no edge, with the reason recorded. It can be revived only by new evidence.

Live trading is never a stage this process can reach. That decision is the user's.

## Each iteration

1. **Orient.** Read the state, open PRs, and anything that finished since the last iteration (backtests, paper days). Record results before starting anything new. Start from the backlog's due items. When a pre-registered judge runs within a week, check its inputs per day (the judge's own days, not just its files) and fix gaps the same evening.
2. **Choose** the backlog item with the most value now, from any of these areas, and say why:
   - research
   - data and simulator fidelity
   - monitoring running algos
   - backend capabilities
   - architecture and code quality
   - frontend

   Prefer work that unblocks or de-risks other work. When the same data keeps saying "no edge", stop mining it: the most valuable item is usually new data or better tools.
3. **Do it to the platform's standard.**
   - Research follows the lifecycle gates.
   - Engineering happens in a git worktree, because the live backend reloads from the main checkout. Each PR is focused, with tests, `pytest`, `ruff`, the frontend lint and build when relevant, and updated docs.
   - PRs carry measured evidence and their limitations.
   - Before opening a PR, check every causal claim and limitation in its text against the code or the data, check new monitoring output against an independent record (e.g. the scorecard), and show that each new test fails without the change.
   - When a challenger consistently beats an algo's shipped configuration, open the PR. It is a necessary one. State the relative evidence and the absolute result.
4. **Record** the outcome in the research log and the register, and update the backlog. Edit backlog items in place; when the backlog passes ~15 KB, archive it unchanged and rewrite it with open items only.
5. **Retrospect** briefly: what slowed this iteration, what went wrong, and what tool, data or check would have made it faster or more trustworthy. Add that to the backlog. Once a day, log a line of process metrics: PRs opened and merged, PRs later found wrong, and lessons that repeated an existing one. A rising repeat count means a lesson needs a check (a test, a script or a hook), not more prose. Changes to this process itself go to the user as a proposal; never edit this file yourself.

## Paper trading

It's allowed for forward tests, simulator checks and new algos on paper. Right before acting, confirm that `/health` reports `paper_trading` and that the account is a paper one (`DU…`). If you can't confirm both, don't act. Leave positions protected and report what you did.

## Hard limits

- Nothing on a live account: no orders, no algo starts.
- Restart the backend only to pick up a merged PR: pull main first, then `./start.sh restart`, and check `/health` afterwards.
- Never write into backend/algo/logs/.
- Don't merge PRs.
- Don't change this command; propose changes to the user.
- The guard hook (`~/.claude/hooks/ibclient_guard.py`) enforces several of these. Only the user changes it.
