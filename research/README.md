# research/

Scripts that decide things. They live in the repo (not in `backend/backtest/results/`, which is
git-ignored and exists only on the machine that ran the research) because a pre-registered rule is
only credible if the exact script that judges it is versioned. Not under `backend/` either: a `.py`
file created or changed there reloads the live backend.

Run from the repo root with the project venv; the tick judges need `pip install -r
requirements-research.txt` (numpy). Each reads the recordings in `backend/backtest/data/` of the
checkout it runs in, so run them in the main checkout where the data is.

## judges/

| Script | Hypothesis (research log) | Data | Usage |
|---|---|---|---|
| `tick_judge.py` | **H-TICK1**: SPY / QQQ tick signals (top-of-book size imbalance `L1`, signed flow `FLOW`, cross-name lead `LEAD`) at 1 / 5 / 30 s against a taker round trip at $100k | `data/ticks` | `tick_judge.py [--dir DIR] TUNE_DAYS -- JUDGE_DAYS` |
| `qfill_judge.py` | **H-QFILL**: the same signals entered passively at our own side of the touch, with a pessimistic (last in the queue) and an optimistic fill model, 5 s timeout | `data/ticks` | `qfill_judge.py [--dir DIR] TUNE_DAYS -- JUDGE_DAYS` (needs `tick_judge.py` beside it) |
| `cmaker_judge.py` | **H-CMAKER**: a contrarian maker at the touch on a one-sided Level 2 book | `data/book` | `cmaker_judge.py DAY,DAY,...` |
| `fade_judge.py` | **H-FADE**: fading a book lean | `data/book`, `data/book_ttr` | `fade_judge.py DAY,DAY,...` |
| `cost_frontier.py` | **H-COST**: round-trip cost (spread plus IBKR fixed commission) by order size, taker vs maker entry | `data/quotes` | `cost_frontier.py` |
| `explore_signals.py` | the book-signal detector the two book judges share | | imported |
| `tick_synth.py` | a synthetic tick generator, to smoke-test the tick judges (the numbers mean nothing) | | `tick_synth.py OUT_DIR K` |

Days are `YYYY-MM-DD`. The tune days pick one (signal, horizon) per symbol; the judge days decide.

## Rules that make a result count

- **Pre-register before looking:** the metric, the tune / judge split, the number of variants and
  the pass rule go into the research log (`strategy-research-log.md` in the Claude memory folder)
  before any real data is read. Each script's docstring carries its own rule.
- **Judge once.** A judge run on the real days is the verdict. Re-running it with a tweak is a new
  variant and counts against the discount the log keeps per dataset.
- **Do not mix regimes.** Trading hours are planned to extend from December 2026: the judge days of
  H-TICK1 and H-QFILL are the days before that change, and later days are a separate sample with its
  own pre-registration.
- **Smoke-test on synthetic data first** (`tick_synth.py`), then run the judge on the real days.
- The scripts print what they measured; saving the output and the verdict in the log is part of
  the run.

`scripts/simulate_tick_day.py` is not a judge: it is a regression test for the tick pipeline
(recorder, Parquet, S3). See [scripts/README.md](../scripts/README.md).
