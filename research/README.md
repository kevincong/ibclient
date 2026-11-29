# research/

Scripts that decide things. They live in the repo (not in `backend/backtest/results/`, which is
git-ignored and exists only on the machine that ran the research) because a pre-registered rule is
only credible if the exact script that judges it is versioned. Not under `backend/` either: a `.py`
file created or changed there reloads the live backend.

Run from the repo root with the project venv; the tick tools need `pip install -r
requirements-research.txt` (numpy). Each reads the recordings in `backend/backtest/data/` of the
checkout it runs in, so run them in the main checkout where the data is.

## Public and private

This folder holds what is generic: the rules below, the registry format and its checker, the shared
helpers (`tick_synth.py`, `explore_signals.py`) and the judges of ideas that **failed** (negative
results cost nothing to share). An **open** hypothesis, one that might be worth something, lives in
`research/private/` instead: git-ignored like `backend/algo/private/`, with its own `judges/`,
`tests/` and `REGISTRY.md` in the same format. Its public registry row is a stub (ID, date, verdict,
script `private`) so the numbering stays append-only; `check_registry.py` checks both and matches
each stub to its private row. A private idea that FAILS can be published: move its judge to
`judges/` and copy its row over the stub. The nightly S3 sync backs `research/private/` up under
`sensitive/private/`.

## judges/

| Script | Hypothesis (research log) | Data | Usage |
|---|---|---|---|
| `lead_lag.py` | **H-LEAD**: does one liquid name's 5-second move lead another's? | `data/quotes` | `lead_lag.py` |
| `pass_entry.py`, `pass_sweep.py` | **H-PASS / H-PASS2**: after the ttr book signal, does resting at the touch beat crossing the spread (and tuned, net of costs)? | `data/book` | `pass_entry.py`, `pass_sweep.py` |
| `cost_frontier.py` | **H-COST**: round-trip cost (spread plus IBKR fixed commission) by order size, taker vs maker entry | `data/quotes` | `cost_frontier.py` |
| `explore_signals.py` | the book-signal detector the book judges share | | imported |
| `tick_synth.py` | a synthetic tick generator, to smoke-test tick judges (the numbers mean nothing) | | `tick_synth.py OUT_DIR K` |

Days are `YYYY-MM-DD`. The tune days pick one (signal, horizon) per symbol; the judge days decide.

## REGISTRY.md

[REGISTRY.md](REGISTRY.md) is the index of every experiment: the question, the data, how many
variants it cost, whether the rule was written first, the verdict and the script. The reasoning and
the numbers stay in the research log; the registry is what you read to find a result, to see what is
still open, and to discount a pass by the variants already spent on that dataset (its second table).
`python research/check_registry.py` validates it, and a test runs it in CI, so a judge script cannot
be added without a row and a row cannot point at a missing script. Some older judges still exist only
in the git-ignored results folder of the machine that ran them (marked `local:`); move one into
`judges/` when it is used again.

## What lives here, and what does not

This folder holds the research infrastructure and the judges of ideas that were tested and failed:
they document why things do not work, which is the point of a project that claims no edge. A
hypothesis that looks promising is a different case: its judge belongs in a private repository,
written there before its data is read (the commit timestamp keeps the pre-registration credible),
and a `PASS` row is not published here without the owner's decision. Nothing needs to move today;
the trigger is the first `PASS` in the registry. Never commit account numbers, bucket names, keys or
personal paths: `backend/backtest/redact.py` masks them in output, and the tests grep for paths.

## Rules that make a result count

- **Pre-register before looking:** the metric, the tune / judge split, the number of variants and
  the pass rule go into the research log (`strategy-research-log.md` in the Claude memory folder)
  before any real data is read. Each script's docstring carries its own rule.
- **Judge once.** A judge run on the real days is the verdict. Re-running it with a tweak is a new
  variant and counts against the discount the log keeps per dataset.
- **Do not mix regimes.** Trading hours are planned to extend from December 2026: a test
  pre-registered on the days before that change is judged on them alone, and later days are a
  separate sample with its own pre-registration.
- **Smoke-test on synthetic data first** (`tick_synth.py`), then run the judge on the real days.
- **Check the days before judging them:** `python -m backtest tickcheck DAY ...` (from `backend/`) must
  show no FAIL for every tune and judge day (order, crossed quotes, regular-session coverage, gaps,
  prints outside the quote). A day that FAILs is left out, and that is written in the log before the
  judge runs, never after.
- The scripts print what they measured; saving the output and the verdict in the log is part of
  the run.

`tests/test_algo_replay.py` (a synthetic day for every intraday algo) and `scripts/simulate_tick_day.py` are not judges: it is a regression test for the tick pipeline
(recorder, Parquet, S3). See [scripts/README.md](../scripts/README.md).
