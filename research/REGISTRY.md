# Experiment registry

One row per experiment the research loop has run, so a result can be found, trusted and not
repeated by accident. The full reasoning, with the numbers, is in the research log (kept in the
Claude memory folder, not in the repo); this table is the index: what was asked, on which data,
how many variants were tried, whether the rule was written down first, the verdict, and where the
script is. `python research/check_registry.py` validates it (CI runs it as a test).

**Verdicts:** `PASS` met its pre-registered rule; `FAIL` did not; `OPEN` pre-registered, waiting
for its data or its judge day; `MEASURED` a measurement with no pass or fail; `EXPLORED` looking
around on design data, not a test (its variants still count against the dataset).
**Pre-reg** says whether the rule was written before the data was read (`yes`), not (`no`: an early
exploratory result, discount it), or does not apply (`n/a`). **Script:** `judges/<file>` in this
repo; `CLI: ...` a command of the `backtest` tool; `local: <path>` a script that exists only in the
git-ignored results folder of the machine that ran it (not reproducible from a clone: move it into
`judges/` when it is used again); `none` nothing was kept.

## Names and permanence

- **R-numbers** (R01, R02, ...) number the rows in the order they were added. **Append-only:** a row
  is never deleted or renumbered. A re-run, a tuned variant or a retest is a new row; a row that was
  superseded keeps its own verdict and gets a note pointing at the newer one. The checker enforces
  unique, increasing IDs; a deleted row would also show in the diff of the PR.
- **`H-` labels** are the handles the research loop gives a pre-registered hypothesis, used in the
  research log, the judge scripts and the PRs: `H-<WORD>` (`H` for hypothesis, a word for the idea),
  and `H-<WORD>2` for a tuned or revised re-run. A label is permanent and is never reused for a
  different idea. They are this project's own convention, not an industry standard, and they start
  at 2026-11-26; earlier experiments are described in plain words in rows R01-R19.

| Label | Stands for | Row |
|---|---|---|
| H-ON1 | overnight test 1: SOXL/SOXS in the overnight session | R08 |
| H-COST | the cost frontier: round-trip cost by order size | R20 |
| H-PASS, H-PASS2 | passive entry (rest at our own side of the touch), then its tuned re-run | R21, R22 |
| H-LEAD | lead-lag: does one name's move lead another's | R23 |

<!-- registry:start -->
| ID | Date | Question | Data | Variants | Pre-reg | Verdict | Evidence | Script |
|---|---|---|---|---|---|---|---|---|
| R01 | 2026-11-17 | Opening-range breakout: any range, universe, stop or target with an edge? | 60-day 1-min set; then year and Y0 sets | ~1,150 | no | FAIL | profitable in 8% of configs; the first minutes' return does not predict the day; year H1 -$161 / H2 -$321; Y0 20 symbols -$1,474 on 640 trades | CLI: python -m backtest sweep orb |
| R02 | 2026-11-23 | Does the Level 2 imbalance that top trade rate trades on predict the next move? | book recordings 11-16..20, 809 symbol-days | 1 | no | FAIL | measured edge about 0.02 (0.01-0.04) vs a half-spread of about 16 bp; the signal moves about 5 bp | CLI: python -m backtest edge |
| R03 | 2026-11-26 | Order-flow imbalance scalps on SPY | paper fills (61 round trips) and 1-min sets | not recorded | no | FAIL | gross -$0.5..+$0.5 a trade vs $2 fees; target-before-stop 39% vs 43% for a random walk | CLI: python -m backtest run order_flow_imbalance |
| R04 | 2026-11-18 | VWAP reversion on SPY / QQQ | year 1-min set | not recorded | no | FAIL | year H1 -$693 / H2 -$535; gross about +$0.11 a trade | CLI: python -m backtest run vwap_reversion |
| R05 | 2026-11-18 | Overnight-gap continuation across universes | 4 universes (scanner, 20 year names, 47 large caps, IB gap scans) | not recorded | no | FAIL | no edge in 4 universes; the algo is retired | CLI: python -m backtest run gap_continuation |
| R06 | 2026-11-24 | Revive gap continuation on IB's market-wide gap lists | Scan Recorder days 11-24..12-08 (judge; 12-09..12-15 holdout unread) | 1 | yes | FAIL | judge 12-15: net -786.43 on 50 trades (t -1.83) vs -376.21 on the TOP_TRADE_RATE scanner's names; neighbours (3 / 8 positions) and +5 bp spread also lose | none |
| R07 | 2026-11-24 | SOXL/SOXS regime switch on an unseen year | 2024-11..2025-11 split-corrected | not recorded | yes | FAIL | the signal loses before fees: -23 / -35 bp a trade, 433 trades, t -2.7 | CLI: python -m backtest run soxl_soxs |
| R08 | 2026-11-26 | H-ON1: would SOXL/SOXS earn net in the overnight session? | 255 nights 2025-11..2026-11, overnight bars | 0 before | yes | FAIL | 197 trades; H2 net -37.8 bp, t -2.84; all -30.6 bp, t -2.42 | local: results/overnight_on1/on1.py.txt |
| R09 | 2026-11-25 | Pairs trading on 26 ETF pairs over 20 years | 20 Y adjusted daily | not recorded | yes | FAIL | gross +19..+26 bp a trade before 2017, 0 since (n 1,954); no sizing or fee change helps | local: results/pairs20/run.py |
| R10 | 2026-11-24 | RSI(2) pullback on index ETFs over 20 years | 20 Y adjusted daily, 38 unseen ETFs | not recorded | yes | FAIL | judge 2017-24 excess over drift +5.4 bp (t 1.4); under a 12 bp stress -6.6 | local: results/rsi2_unseen/run.py.txt |
| R11 | 2026-11-25 | Dual momentum vs holding SPY | daily replay 2017-08..2026-11 | 7 on the dataset | yes | FAIL | +78.7% vs SPY +185.8%, max drawdown 24% vs 34%; kept on paper by choice | CLI: python -m backtest daily |
| R12 | 2026-11-23 | News sentiment on six months of IB headlines | 33k headlines Jun-Nov 2026 | not recorded | yes | FAIL | defaults -$413 on 205 trades; the filtered variant +$25 on 27 trades, t 0.1 | CLI: python -m backtest run news_sentiment |
| R13 | 2026-11-25 | Option regime playbook on synthetic option prices from real IV indexes | 2008-2026 | not recorded | yes | FAIL | -0.09 R a trade on the judge period, t -5.6; 0 live trades (no OPRA) | none |
| R14 | 2026-11-20 | Cross-asset time-series momentum | xasset 15 Y daily | 20 on the dataset | yes | FAIL | Sharpe 0.46 / 0.56 vs 60/40 1.16 / 0.64 | CLI: python -m backtest daily |
| R15 | 2026-11-20 | Sector rotation | xasset 15 Y daily | in R14 | yes | FAIL | Sharpe 0.78 / 0.69 vs SPY 1.05 / 0.71; 0 of 9 neighbours beat SPY in H2 | CLI: python -m backtest daily |
| R16 | 2026-11-20 | Low-volatility stocks (twice, second on the point-in-time S&P 500) | lc15, sp500px | 10 + 28 on the datasets | yes | FAIL | 1.30 / 0.36 vs the equal-weight members 1.08 / 0.55; 0 of 9 neighbours | CLI: python -m backtest daily |
| R17 | 2026-11-20 | 12-1 month stock momentum on the point-in-time S&P 500 | sp500px | in R16 | yes | FAIL | Sharpe 0.93 / 0.63 vs SPY 1.05 / 0.72; 0 neighbours beat SPY | CLI: python -m backtest daily |
| R18 | 2026-11-20 | Post-earnings drift, long side | sp500px + SEC 8-K dates | in R16 | yes | FAIL | Sharpe 1.02 / 0.43 vs SPY 1.05 / 0.72; no surprise-ordered drift in either half | CLI: python -m backtest daily |
| R19 | 2026-11-20 | VIX term-structure timing and volatility-managed SPY | vixdata (VIX, VIX3M, VIX9D daily) | 20 on the dataset | yes | FAIL | term timing 0.78 / 0.54 vs SPY 1.06 / 0.65; kept open as a risk-overlay candidate, not an edge | CLI: python -m backtest daily |
| R20 | 2026-11-28 | H-COST: round-trip cost by order size and order type | Quote Recorder 5-s quotes 11-23..27 | 0 | n/a | MEASURED | SPY 4.4 bp at $5k, 1.4 at $20k, 0.63 at $100k; QQQ 0.83 at $100k; 0.7 bp is the break-even bar, not a pass rule | judges/cost_frontier.py |
| R21 | 2026-11-28 | H-PASS: after the ttr book signal does resting at the touch beat crossing? | book recordings 11-23..27, 620 symbol-days | 1 | yes | FAIL | 257 signals on 4 days; at T = 30 s passive -8.0 bp vs aggressive -31.0 per signal gross, still a FAIL on its rule (detail in the research log) | judges/pass_entry.py |
| R22 | 2026-11-28 | H-PASS2: tune the parameters of passive entries, net of costs | same books | 36 | yes | FAIL | 0 of 30 variants positive on tune; best -2.8 bp | judges/pass_sweep.py |
| R23 | 2026-11-28 | H-LEAD: does one liquid name's 5-s move lead another's? | Quote Recorder 5-s quotes, 8 pairs, 2 horizons | 16 | yes | FAIL | all 16 correlations within +-0.07 and mostly flip sign between days | judges/lead_lag.py |
| R24 | 2026-11-28 | Signal and exit exploration on the same books (5 signal kinds x 4 horizons) | book recordings, 4 days | 20 | no | EXPLORED | the ttr signal's mean gross move is negative at 5-60 s with a median of 0; carried by one day | judges/explore_signals.py |
| R25 | 2026-11-28 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R26 | 2026-11-28 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R27 | 2026-11-28 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R28 | 2026-11-28 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R29 | 2026-11-27 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R30 | 2026-11-25 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R31 | 2026-11-27 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R32 | 2026-11-30 | - | - | - | yes | PASS | pre-registered before its data | none |
| R33 | 2026-11-29 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R34 | 2026-11-29 | - | - | - | yes | FAIL | pre-registered before its data; judged once 2026-11-29 | none |
| R35 | 2026-11-30 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R36 | 2026-11-30 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R37 | 2026-11-30 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R38 | 2026-11-30 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R39 | 2026-11-30 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R40 | 2026-12-02 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R41 | 2026-12-04 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R42 | 2026-12-05 | - | - | - | yes | FAIL | pre-registered before its data | none |
| R43 | 2026-12-05 | H-1MREV: fade an extreme 1-minute move (absolute return > k x sd of the prior 30, filtered ex ante so 0.31 x the move beats Fixed fees + the spread) at $1,500, out after H minutes; vs top trade rate under the same cap | Scan Recorder TOP_TRADE_RATE names 11-25..12-04 (tune), 1-min TRADES + BID_ASK bars; judge = first 5 RTH days >= 12-07 | 4 (k 3/4 x H 1/3) | yes | FAIL | FAIL at tune: every variant < 0 net and gross (net -27.2..-34.4 bp, $-4.37..-5.11 a trade, t -4.0..-7.4; 0-1 of 7 days > 0; hit 22-28%); judge not run. Top trade rate on the same days: -38.5 bp, $-2.49 a trade (average notional $798). A cost gate before it read move sizes only | judges/mrev_judge.py |
| R44 | 2026-12-05 | - | - | - | yes | PASS | pre-registered before its data | none |
| R45 | 2026-12-07 | H-MKCELL: top trade rate trades only one cell of its entries, defined by what is known at entry (side, spread, 30-min volatility, price, time of day, side x spread: 20 cells), vs trading every cell | top trade rate's real round trips after fees (journal); tune 2026-11-24..12-04 picks at most 2 cells, judge the first 8 regular-session days from 2026-12-07 once | 20 cells | yes | FAIL | FAIL at tune 2026-12-07: of 265 round trips no cell reached the pick bar (n >= 30, mean net > 0, t >= 1.5; the best: long t +0.90, price >= $115 t +0.82, 10:30-14:00 t +0.65, all three carried by one misbooked +$1,269.83 row (R +219); without it only long x spread >= 5 bp is > 0, t +0.06); as pre-registered, the judge did not run | judges/mkcell_judge.py |
| R46 | 2026-12-08 | - | - | - | yes | PASS | pre-registered locally | none |
| R47 | 2026-12-08 | - | - | - | yes | FAIL | pre-registered locally | none |
| R48 | 2026-12-11 | - | - | - | yes | FAIL | pre-registered locally | none |
| R49 | 2026-12-11 | - | - | - | yes | FAIL | pre-registered locally | none |
| R50 | 2026-12-11 | - | - | - | yes | FAIL | pre-registered locally | none |
| R51 | 2026-12-11 | - | - | - | yes | FAIL | pre-registered locally | none |
| R52 | 2026-12-11 | - | - | - | yes | FAIL | pre-registered locally | none |
| R53 | 2026-12-11 | - | - | - | yes | FAIL | pre-registered locally | none |
| R54 | 2026-12-11 | - | - | - | yes | FAIL | pre-registered locally | none |
| R55 | 2026-12-11 | - | - | - | yes | PASS | pre-registered locally | none |
| R56 | 2026-12-12 | - | - | - | yes | FAIL | pre-registered locally | none |
| R57 | 2026-12-12 | - | - | - | yes | FAIL | pre-registered locally | none |
| R58 | 2026-12-12 | - | - | - | yes | FAIL | pre-registered locally | none |
| R59 | 2026-12-13 | - | - | - | yes | FAIL | pre-registered locally | none |
| R60 | 2026-12-13 | - | - | - | yes | FAIL | pre-registered locally | none |
| R61 | 2026-12-13 | - | - | - | yes | FAIL | pre-registered locally | none |
| R62 | 2026-11-24 | - | - | - | yes | OPEN | pre-registered locally | none |
| R63 | 2026-11-25 | - | - | - | yes | PASS | pre-registered locally | none |
| R64 | 2026-12-13 | - | - | - | yes | FAIL | pre-registered locally | none |
| R65 | 2026-12-13 | - | - | - | yes | FAIL | pre-registered locally | none |
| R66 | 2026-12-13 | - | - | - | yes | FAIL | pre-registered locally | none |
| R67 | 2026-12-13 | - | - | - | yes | FAIL | pre-registered locally | none |
| R68 | 2026-12-14 | - | - | - | yes | FAIL | pre-registered locally | none |
| R69 | 2026-12-15 | - | - | - | yes | FAIL | pre-registered locally | none |
| R70 | 2026-12-15 | - | - | - | yes | OPEN | pre-registered locally | none |
| R71 | 2026-12-17 | - | - | - | yes | FAIL | pre-registered locally | none |
| R72 | 2026-12-18 | - | - | - | yes | FAIL | pre-registered locally | none |
| R73 | 2026-12-22 | - | - | - | yes | OPEN | pre-registered locally | none |
| R74 | 2026-12-22 | - | - | - | yes | OPEN | pre-registered locally | none |
| R75 | 2026-12-22 | - | - | - | yes | OPEN | pre-registered locally | none |
| R76 | 2026-12-22 | - | - | - | yes | FAIL | pre-registered locally | none |
| R77 | 2026-12-24 | - | - | - | yes | FAIL | pre-registered locally | none |
| R78 | 2026-12-24 | - | - | - | yes | FAIL | pre-registered locally | none |
| R79 | 2026-12-24 | - | - | - | yes | PASS | pre-registered locally | none |
| R80 | 2026-12-24 | - | - | - | yes | FAIL | pre-registered locally | none |
| R81 | 2026-12-24 | - | - | - | yes | FAIL | pre-registered locally | none |
| R82 | 2026-12-25 | - | - | - | yes | FAIL | pre-registered locally | none |
| R83 | 2026-12-25 | - | - | - | yes | FAIL | pre-registered locally | none |
| R84 | 2026-12-25 | - | - | - | yes | PASS | pre-registered locally | none |
| R85 | 2026-12-25 | - | - | - | yes | FAIL | pre-registered locally | none |
| R86 | 2026-12-25 | - | - | - | yes | OPEN | pre-registered locally | none |
| R87 | 2026-12-25 | - | - | - | yes | FAIL | pre-registered locally | none |
| R88 | 2026-12-25 | - | - | - | yes | FAIL | pre-registered locally | none |
| R89 | 2026-12-25 | - | - | - | yes | FAIL | pre-registered locally | none |
| R90 | 2026-12-25 | - | - | - | yes | FAIL | pre-registered locally | none |
| R91 | 2026-12-25 | - | - | - | yes | FAIL | pre-registered locally | none |
| R92 | 2026-12-25 | - | - | - | yes | FAIL | pre-registered locally | none |
| R93 | 2026-12-25 | - | - | - | yes | FAIL | pre-registered locally | none |
<!-- registry:end -->

## Variants tried per dataset

The more variants a dataset has seen, the less a pass on it means, so the bar rises with them:
`research/judges/multiplicity.py` reads `Count` (a whole number, the lower end of the text beside
it) and gives the t a PASS on that dataset needs, max(2.0, the one-sided 1 - 0.05 / N quantile;
Bonferroni over N = these variants plus the new test's own). A local registry's table of the same
form adds its variants to a dataset of the same name. Raise `Count` when a test or an exploration
reads the dataset, before its verdict goes in: by the test's variants, or by their effective
number when they were measured (`multiplicity.py effective RESULTS.csv`; the text column keeps the
raw number). A PASS names N at least the dataset's count; a
dataset read again after a PASS is listed under a new name (`<dataset> after R<n>`), so that PASS
keeps its N.

<!-- variants:start -->
| Dataset | Variants so far | Count |
|---|---|---|
| 60-day 1-min set | several thousand (ORB alone about 1,150) | 2000 |
| year 1-min set (2025-11..2026-11) | about 40 across 7 algos | 40 |
| Y0 (2024-11..2025-11) | about 10 | 10 |
| 15-year daily (dm_long, adjusted) | 7 | 7 |
| xasset 15 Y adjusted daily | 20 | 20 |
| sp500px (point-in-time S&P 500) | 28 | 28 |
| vixdata | 20 | 20 |
| lc15 (39 large caps) | 10 | 10 |
| book recordings 11-23..27 and quotes (the H-PASS family) | about 60 (H-PASS 1, H-PASS2 36, H-LEAD 16, exploration 20 overlapping) | 60 |
| tick recordings from 11-30 | 0 | 0 |
| Scan Recorder days 11-25..12-04 (1-min bars of the recorded names) | 4 (H-1MREV, R43) | 4 |
| top trade rate journal 11-24..12-04 | 20 cells (H-MKCELL, R45) | 20 |
<!-- variants:end -->

## Adding an experiment

1. Before reading any data: add the row with `Verdict` = `OPEN`, `Pre-reg` = `yes`, the question,
   the data, the pass rule in `Evidence`, and the script in `judges/`. Put the full rule in the
   research log.
   The pass rule's t bar comes from `python research/judges/multiplicity.py "<dataset>" <own
   variants> [<df>]` (df = independent units - 1, e.g. days - 1 for a t on daily means).
2. Run the judge once. Put the verdict and the headline numbers in the row; if you tune and
   re-run, that is a new row or a bumped `Variants`, not an overwrite. A PASS row's Evidence
   carries `t <t> >= bar <bar> (<N> variants on <dataset>[, df <df>])` (`multiplicity.evidence()`
   writes it), and the dataset's `Count` goes up by the test's variants.
3. `python research/check_registry.py` must pass: it re-computes each PASS row's bar from its N
   and df and fails one under it, or naming a dataset the table lacks.
