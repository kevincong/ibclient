# Contributing

Thanks for looking. This is research software for Interactive Brokers: small, focused PRs
with tests are the easiest to review. For anything big, open an issue or a discussion first.

## Set up

Follow [docs/setup.md](docs/setup.md) (IBKR **paper** account, TWS settings, install). To work
on code you only need:

```bash
python3.15 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
(cd frontend && npm install)        # Node 22.12 or newer
```

No IBKR connection is needed for the tests: they use a mocked backend and in-process ASGI.

## Before you open a PR

```bash
scripts/ci_check.sh                 # CI's backend job: ruff check, ruff format --check, mypy, pytest, coverage
scripts/ci_check.sh --frontend      # + npm ci, lint and build, when you touched the frontend
```

It stops at the first failing step, shows that step's output and exits with its code. The last
step fails when the tests run less than 90% of the code (`.coveragerc`): test what you add.

CI runs the same on every PR (backend, Docker image, frontend on Node 22 / 24 / 26) plus a
[gitleaks](https://github.com/gitleaks/gitleaks) scan of the history for secrets. To check locally:
`gitleaks git --redact .`

## Ground rules

- **Branch from `main`**, one focused change per PR, with tests and updated docs.
- **A new route goes into `docs/api.md`, a new setting into the table in `backend/algo/README.md`** or the page
  it belongs to, with its default: `tests/test_docs_match_code.py` fails otherwise.
- **New tests go in a new file** rather than the end of a shared one (two PRs appending to the
  same file conflict).
- **Algo code reads time through `utils.now_ny()` / `clock.monotonic()` and sleeps through
  `asyncio.sleep`**, never `time.time()` or `datetime.now()`, so the backtester runs it
  unchanged.
- **Only the backend talks to IBKR.** Algos and the dashboard are HTTP clients.
- **Order and risk changes** need a paper end-to-end check; say what you ran in the PR.
  `scripts/algo_smoke.py SYMBOL` covers the algos' restarts and closes.
- **Never write into `backend/algo/logs/` from tests.** `conftest.py` redirects it to a temp
  folder; keep it that way.
- **No secrets or account data** in code, tests, fixtures or screenshots.
- Python 3.15 is the project's version (local, CI, Docker); 3.14 syntax such as `except A, B:` is intended and ruff formats it that way.
- Read [CLAUDE.md](CLAUDE.md) for architecture and conventions before touching order or risk
  code.

## A new algo

Algos need evidence, not just an idea. Pre-register the metric and the pass rule, tune on one
period and judge on another, count fees and realistic fills, and report the result even when
it fails. Your own strategies can stay private: see
[Private algos](backend/algo/README.md#private-algos).

## Reporting bugs

Use the issue form. Include the commit, whether it was paper, and a **redacted** log excerpt.
Security problems go through the private report on the Security tab: see
[SECURITY.md](SECURITY.md).
