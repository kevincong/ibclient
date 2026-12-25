# The research team

Five Claude agents that look for a trading rule, and the checks that keep them honest. Their roles are in
[`.claude/agents/`](../../.claude/agents); a Claude Code session in this repo coordinates them.

| Role | How many | Does | Never sees |
|---|---|---|---|
| [Researcher](../../.claude/agents/algo-researcher.md) | 3, a direction each | finds at most two ideas and tests them | a day after the data copy ends |
| [Skeptic](../../.claude/agents/algo-skeptic.md) | 1 | repeats each result with its own code and tries to break it | the same |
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
