# The research team

Claude agents that look for a trading rule, or for a better version of one that runs, and the checks that keep them honest. Their roles are in
[`.claude/agents/`](../../.claude/agents); a Claude Code session in this repo coordinates them.

| Role | How many | Does | Never sees |
|---|---|---|---|
| [Researcher](../../.claude/agents/algo-researcher.md) | 3, a direction each (2 to improve an algo) | finds at most two ideas and tests them | a day after their data copy ends |
| [Skeptic](../../.claude/agents/algo-skeptic.md) | 1 | repeats each result with its own code and tries to break it | the judge's days |
| [Judge](../../.claude/agents/algo-judge.md) | 1 | writes the deciding test from the written rule | any result |

The coordinator prepares the data, starts the roles, locks the judge's scripts and runs each one once. The
script decides, not an agent.

## A run

```bash
python research/agents/make_data.py OUT_DIR LAST_DAY       # the researchers' copy: nothing after LAST_DAY (--fees FILE: borrow rates too)
python research/agents/check_run.py check RUN              # are the rules kept? (after every step)
python research/agents/check_run.py lock RUN ID            # judge/ID.py may not change from here on
python research/agents/check_run.py judge RUN ID           # once, after the last judge day
```

A run is a folder in `research/private/agents/` (git-ignored: open ideas aren't published):

```
run.json        question, researchers, last_seen_day, judge_first, judge_last
ideas/ID.json   id, researcher, rule, versions, registered, status (open / dropped / finalist), skeptic
work/           everybody's scripts and output
judge/          ID.py, its lock, its verdict
```

1. **Data.** The copy ends on `last_seen_day`; the judge's days come after it.
2. **Research.** The three researchers work side by side. The rule is written down before a result is read.
3. **Attack.** The skeptic gives each candidate `survives` or `broken`. At most three survivors become finalists.
4. **Lock.** The judge writes a script for each finalist, tests it on made-up markets, and it is locked by its fingerprint.
5. **Judge.** Once, on the unseen days. Then the verdict goes into the [registry](../REGISTRY.md), failed ones too.

`check_run.py` refuses more than two ideas a researcher, four versions an idea or three finalists; a finalist the skeptic
didn't pass; scripts that read the full data instead of the copy; a script changed after its lock; a run before the last
judge day is over; and a second run. It can't see what an agent was told: that a judge knows no result is up to the coordinator.

## The pass rule

On the unseen days, after commissions and the real spread, all of:

- mean net result a day > 0, with t over days at least the bar for the number of finalists (`judges/multiplicity.py`);
- > 0 without its best day, and without its best stock;
- > 0 with costs raised by half;
- at least 60 trades on at least 12 days;
- better than the algo it would replace on the same days, if there is one.

A pass earns a place on the paper account, with its expected result written down. It is not proof of an edge.

## Improving an algo that runs

A team of four (two researchers, skeptic, judge) for one algo: one researcher asks when to get in or stay out, the other how to
get out and what the trade costs. The dollars in a trade stay what they are: a larger one is the owner's decision.

`run.json` then has `algo`, `rounds` (at most three, each `last_seen_day`, `check_first`, `check_last`), `judge_first`, `judge_last`
and `final_tests`: how many final tests are planned over all algos, which sets the t printed beside the result.

```bash
python research/agents/make_bars.py RUN/data/round1 FIRST LAST SPY QQQ --data backend/backtest/data/spyqqq1m    # practice
python research/agents/make_bars.py RUN/check/round1 FIRST LAST SPY QQQ --data backend/backtest/data/spyqqq1m   # skeptic only
```

1. **The current algo first.** The coordinator rebuilds its rule in one script for everybody. Its trades must agree with the backtester's on
   practice days before anything is compared: both versions then get the same prices, fills and costs.
2. **A round.** At most two ideas a researcher, four versions each, on the practice days. An idea carries its `round`; the
   researcher names one version (`chosen`, counted from 0) before the skeptic looks.
3. **The check.** The skeptic tests that one version on the round's check stretch, once. If it is broken, the next round may
   practise on that stretch too, and is checked on a new one.
4. **The final test.** The judge gets the two rules and the pass rule as text without a result. Before the lock its script runs on
   practice days and must give the numbers known from there. One finalist, locked and run once as above. If nothing survives three rounds, there is none.

**It passes when it beats the current version**; it needn't prove an edge (the owner's rule since 2026-12-25). On the unseen
days the new version minus the current one, a day, must be:

- > 0 after costs, and > 0 in both halves;
- > 0 **before costs** too: against a losing algo a version that only trades less saves commission and wins;
- > 0 without its best day, and > 0 with costs raised by half;
- from at least half as many trades as the current one, unless the new version makes money itself.

The script prints t over days beside `--bar` (handed over by `check_run.py`: what a t must reach for the number of final tests
planned). It doesn't decide, but it belongs in the pull request: made-up markets with nothing in them passed a list like this one
about 20% of the time. Two rules follow from that:

- **Write down who becomes the finalist before a check stretch is opened**: among the versions that beat the current one there,
  the one with the largest gain. Without a winner there is no final test, and its days stay unread.
- **Run the finalist on the symbols the algo really trades before quoting a result in dollars.**

The script also prints `MAKES MONEY YES` or `NO`: better than now can still be a loss. A pass becomes a pull request that says
which; the changed algo then runs through the backtester, with its real code, before it is merged.

## The first run: a new algo on the most active stocks

Question: is there a simple rule that makes money on the names of IB's `TOP_TRADE_RATE` scanner? Only the screener is given.
The algo is written from scratch; it doesn't have to resemble `top_trade_rate_algo.py`, which loses a little even before fees.

| Direction | Asks |
|---|---|
| Direction | where these stocks go over the next 15 to 120 minutes |
| Relative | one of them against its sector or another stock, so that the market cancels out |
| Cheap trading | waiting at the bid or ask instead of paying the spread, and when not to trade at all |

The owner's rules for it: simple (one entry, one exit, one stop, at most four numbers to choose); out by the close; shorts only in
stocks whose last borrow rate before the day is at most 5% a year (unknown = no short). `top_trade_rate` keeps running on paper
as the comparison.

What must stay from the platform, whatever the rule: orders through `BackendClient`, a stop at the broker from the first
fill, the ownership ledger, flat by the close, and the paper account first.
