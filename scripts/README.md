# scripts/

Operating tools that live outside `backend/` (a `.py` file under `backend/` reloads the live
backend, so research and operations scripts stay here). Only `fee_probe.py`, `smoke.py --orders` / `--session-orders`, `agent_smoke.py --orders` and `algo_smoke.py` place (paper) orders. Run them
from the repo root; the Python ones use the project venv (`.venv/bin/python scripts/<name>.py`).

| Script | What it does | When | Changes anything? |
|---|---|---|---|
| [`preflight.py`](preflight.py) | Pre-open check: paper + DU account, IB connected, market data live, every algo and recorder running, not stale and on current code, the dashboard (also at the phone's Tailscale address), free disk, S3 settings and credentials, the last sync's result, the last tick day's `tickcheck`, and stop fills saved without their stop quote (warns when an owner that usually has one loses it on the last saved day). Prints `OK` / `WARN` / `FAIL`; exit 1 on any FAIL | before each session; any time something looks off | no |
| [`after_close.sh`](after_close.sh) | The daily data routine: fills, ORB, top trade rate and gap continuation reconcile (from the saved fills; ttr on its recorded books, gap on the recorded scans' bars), bars (+ 5-s quotes around every order and the day's markouts, `markout.txt`), P&L check, tick data check (`tickcheck`), fees on both plans and execution quality (`fees.txt`, `execq.txt`), tick gzip/Parquet with its size report, then the S3 copy | once after the close, 16:05+ | writes data files |
| [`tick_close.sh`](tick_close.sh) | Converts the closed tick days and the other finished data CSVs (Parquet), re-runs tickcheck on the whole day just closed and runs the S3 sync | once a day after midnight New York time | writes data files, uploads to S3 |
| [`verify_backup.py`](verify_backup.py) | Compares what a sync promises with what is in the bucket: missing files, size differences, missing archives, stale prefixes. Exit 1 if something is missing | weekly, and after any sync failure | no (lists the bucket) |
| [`restore_from_s3.sh`](restore_from_s3.sh) | Restores the backup into a scratch folder (never over live data); `--only` one tier, `--dry-run` | disaster recovery; a yearly rehearsal | writes only under `--dest` |
| [`aws_bootstrap.sh`](aws_bootstrap.sh) | Creates the private bucket, its lifecycle rule and the upload-only IAM user. Prints the commands; `--apply` runs them; refuses the root user; never creates an access key | once per bucket | only with `--apply` |
| [`disk_report.py`](disk_report.py) | Data size by tier, free disk, and an estimate of days until full from the tick growth | weekly, or when the disk gets low | no |
| [`rotate_logs.sh`](rotate_logs.sh) | Gzips and empties `logs/*.log` over `MAX_MB`, keeps the newest `KEEP` archives | weekly, or from a scheduler | trims `logs/` only |
| [`simulate_tick_day.py`](simulate_tick_day.py) | Regression test of the tick pipeline: a simulated day through the real recorder, the closed-day rule, Parquet, exact read-back; `--scale` sets the size, `--s3 --admin-profile P` adds the real sync, verify, download and cleanup (deletes its own test objects) | after changing the recorder, `ticks.py`, `offsite.py` or the AWS setup | only with `--s3` (test objects, deleted at the end) |
| [`fee_probe.py`](fee_probe.py) | **Places paper orders.** Tagged `probe:tiered` round trips: a resting BUY at the bid (`--maker`, $20-100; adds liquidity) and a marketable round trip (`--taker`, under $2.50); refuses unless paper + DU, RTH, live data and the symbols are nobody else's; ends flat; prints charged vs `costs.order_cost` (Tiered / Fixed) and adds the execIds to `excluded.json`; `--dry-run` checks the guards only | after a pricing or trading-hours change (first 2026-11-30; again after 12-06) | paper orders, `excluded.json` |
| [`restart_algos.py`](restart_algos.py) | Restarts running algos so they load the code / `run_env` on disk (`--stale`: only those `/algos/` reports stale; `--only`, `--first`), one at a time through the backend's stop / start, each checked: running current code, same owned symbols, broker stops `ok` again; stops at the first failure. Plan only without `--yes`; paper (DU) + connected only; not in RTH without `--during-rth` | after a deploy; before a routing change | stops / starts algos (never orders) |
| [`smoke.py`](smoke.py) | Every API route against the live backend: status, envelope, non-empty data, broken numbers (NaN, `Decimal(`); fails on a route it neither calls nor lists with a reason; a GET passing on retry is FLAKY; `--log` groups the backend log's warnings / errors; **`--orders SYM` places paper orders**: limit / stop-limit placed and cancelled, a 1-share buy, stop, close; refuses unless paper + DU, RTH and a symbol nobody trades; ends flat; fills to `excluded.json`; **`--session-orders SYM`** (extended hours / overnight): a far limit through the session's venue (as the algos route it) accepted, then cancelled, never filled. Part of [docs/full-check.md](../docs/full-check.md) | after a dependency or TWS upgrade; any time | read-only without `--orders` |
| [`agent_smoke.py`](agent_smoke.py) | The trading agents against the real things: the SDK, Claude access (free), today's model cost against the cap, limits for this account; `--claude` makes one real run with the small model (under a cent); **`--orders SYM` places paper orders**: the whole workflow with scripted answers (entry with its stop, stop moved, lost stop put back, close); refuses unless paper + DU, RTH, live data and a symbol nobody else trades; ends flat; its fills are left out of the scorecard | after a change to `backend/agents` or the order path; `--orders` also after a TWS upgrade | only with `--orders` (paper) |
| [`agent_scores.py`](agent_scores.py) | Did the trading agent's forecasts come true? How many did, how sure it was, how far the stocks went its way next to SPY; whether its first reader sorts better than chance. Measures the ones that are over first (daily prices from the backend) | any time; the agent's process does the same after each close | writes the agent's own records (`backtest/data/agent_desk`) |
| [`algo_smoke.py`](algo_smoke.py) | **Places paper orders** (`algo_smoke.py SYM`, regular hours, 43 small ones, 26 fill): the algos' own classes restart and close in a stock that is also held by hand. A restart takes over its own shares and stop only, a close leaves the others' shares and stops, nothing is sold twice, a start during an outage waits. Same refusals as `agent_smoke.py --orders`; ends flat, fills left out of the scorecard. The tests run all of it on a fake IB | after a change to the algos' order, stop or restart code, and in the [full check](../docs/full-check.md) | paper orders |
| [`pnl_check.py`](pnl_check.py) | Scorecard vs each algo's own logged exit P&L (step 7 of `after_close.sh`) | by `after_close.sh` | no |
| [`algo_activity.py`](algo_activity.py) | Each trading algo's day from its run logs: orders, fills, skips and errors with their most frequent reasons; IDLE = no fill in 3 / 10 / 20 / 45 / 65 trading days by horizon (intraday / multi-day / multi-week / multi-month), with what it waited for; a day without a fill also lists its top skips (step 7a of `after_close.sh`, `activity.txt`) | by `after_close.sh` | no |
| [`ci_check.sh`](ci_check.sh) | CI's gates locally, in CI's order: `ruff check`, `ruff format --check`, `mypy`, `pytest` with its coverage (at least 90%, `.coveragerc`) (`--frontend`: + `npm ci`, lint, build); stops at the first failing step with its output and exit code; a test keeps its commands equal to `ci.yml`'s backend job. Uses the checkout's `.venv`, in a worktree the main checkout's | before every commit / PR | no |
| [`sync_wiki.py`](sync_wiki.py) | Mirrors the repo's markdown to the GitHub wiki | by CI on every push to `main` | the wiki |

## Safe by design

- **Read-only on the account.** Apart from `fee_probe.py`, `smoke.py --orders` / `--session-orders`, `agent_smoke.py --orders` and `algo_smoke.py` (paper only), none of them talks to the order endpoints (`restart_algos.py` stops and starts algos, paper only, and places no order); `preflight.py` only
  reads `/health` and `/algos/`. `after_close.sh` and `tick_close.sh` read fills and bars.
- **Nothing sensitive in the output.** `preflight.py`, `verify_backup.py` and the sync report pass
  through `backend/backtest/redact.py`: IBKR and AWS account numbers, access key ids, e-mail
  addresses, webhook URLs, long tokens and your home folder are masked, and the bucket name is
  shown as `<bucket>`. It is safe to paste or post that output; still read it first.
- **No secrets in the repo.** Settings come from `.env` (`TICK_S3_BUCKET`, `AWS_PROFILE`,
  `AWS_REGION`); keys stay in `~/.aws/credentials`. The scripts never create or print a key.
- **Upload-only credentials.** The platform's AWS user can put and list, not read or delete. The
  restore and bootstrap scripts need an admin profile you pass by name, and refuse the root user
  (bootstrap) or the live repo folder (restore).
- **Dry runs first.** `restore_from_s3.sh --dry-run`, `aws_bootstrap.sh` (prints unless
  `--apply`), `rotate_logs.sh --dry-run`, `python -m backtest data --sync --dry-run`.

The scripts that judge hypotheses live in [research/](../research/README.md), not here.

Details and the surrounding procedures: [docs/runbook.md](../docs/runbook.md) (checks, after the
close) and [docs/data.md](../docs/data.md) (the data, the backup, restoring).
