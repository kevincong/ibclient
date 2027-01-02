# Runbook

Commands for operating the platform day to day, and for moving work between machines. Back to the [README](../README.md).

Commands used to operate the platform day to day, grouped by job. Run them
from the repo root unless a block says otherwise. `jq` is optional (`brew
install jq`); every check below also works without it by reading the JSON.

## Before acting on the account: is this paper?

```bash
curl -s localhost:8000/health | jq '{mode, accounts, session, ib_connected, ib_server_connected, live: .market_data.live}'
```

Anything that places, cancels or starts something needs `mode` =
`paper_trading` **and** an account starting with `DU`. If either is not so,
stop.

## Daily checks (any time)

```bash
# Every algo: running?, stale settings?, what it owns, stop coverage of each owned symbol
curl -s localhost:8000/algos/ | jq '.data[] | {key, running, run_env_stale, owned, owned_stale, protection}'
# Positions and working orders
curl -s localhost:8000/positions/ | jq '.data[] | {symbol, position, avgCost}'
curl -s localhost:8000/orders/open | jq '.data[] | {orderId, symbol, action, orderType, auxPrice, orderRef, status}'
# Today's fills, P&L
curl -s localhost:8000/orders/executions | jq '.data | length'
curl -s localhost:8000/account/pnl | jq .data
# One algo's latest run log
curl -s 'localhost:8000/algos/top_trade_rate/log?lines=40' | jq -r '.data.lines[] | "\(.time) \(.text)"'
tail -f logs/backend.log                    # the backend's own output (./start.sh logs follows both servers)
```

What to look for:
- `protection` status `none` / `over` / `under` with `expected: true`: a
  position without exactly one stop. `owned_stale`: symbols the algo's ledger
  still lists but the account no longer holds.
- `run_env_stale` not `{}`: the algo runs with old pinned settings; restart it
  (below).
- The dashboard shows the same: algo cards, the Positions table ("No stop (by
  design)" for algos that hold without a broker stop), the paper scorecard.

## The account's day loss limit

Past 3% of its value lost in a day (`IB_DAY_LOSS_PCT` in `.env`; open positions count) a live account opens nothing new until
the next trading day, whoever asks: algos, dashboard, Claude. Closes and stops work, nothing is sold for you, and entry orders
already working stay (cancel them with *Cancel all orders*, which also cancels stops). On paper it is a banner and a
Discord alert; `IB_DAY_LOSS_BLOCK_PAPER=1` lets it block there too. **Before the first live use**, try it on paper: that setting and a tiny
`IB_DAY_LOSS_PCT` (0.01), restart, wait until `hit_at` is set, then a small buy must be refused (403) and a close must go out; take both
settings out and delete `logs/day_loss.json` afterwards. `curl -s localhost:8000/health | jq .day_loss` shows the limit, the day so far and `hit_at`. An order that must go
out anyway goes through TWS itself.

## Start / stop algos (paper only)

```bash
curl -s -X POST localhost:8000/algos/top_trade_rate/start -H 'content-type: application/json' -d '{}'
curl -s -X POST localhost:8000/algos/top_trade_rate/stop                 # SIGINT: positions keep their broker stops
curl -s -X POST 'localhost:8000/algos/top_trade_rate/stop?flatten=true'  # closes only this algo's positions, then exits
```

Restart an algo (stop, wait ~10 s, start) after a PR that changes it or its
`run_env`, ideally while it holds nothing (`owned` = `{}`); a restart adopts
open positions, and after any restart with positions check its `protection`.

`scripts/restart_algos.py --stale` does that for every running algo whose code or
`run_env` is stale (`/algos/` `code_stale` / `run_env_stale`), one at a time: stop, wait,
start with its sessions, then check it runs current code, still owns its symbols and has
its broker stops `ok` again; it stops at the first algo that fails a check. It prints the
plan only until `--yes`, refuses unless paper (DU) and connected, and during the regular
session unless `--during-rth`. `--first soxl_soxs,news_sentiment` restarts those first
(the algos whose software stops trade overnight, e.g. before a routing change such as 2026-12-06's).

`./start.sh stop` stops every algo too (SIGINT, as above) and saves which were
running, with their sessions, to `logs/stopped_algos.txt`. An algo with an order in
progress finishes it first, so the backend is stopped only after them; one still running
after 30 s is named: check its orders and stops in TWS. `start`, `restart`
and `deploy` never start algos; they print `NOT RUNNING: ... algo(s) stopped by
'./start.sh stop'` while that file lists any. `./start.sh resume` starts them
again through the backend (each with its pinned `run_env`) and keeps only the
ones that failed in the file.

## Pick up merged PRs (deploy)

```bash
./start.sh deploy-check   # what a pull would change; refuses ignored paths, symlinks, local edits to incoming files; FROZEN lines = incoming files a frozen judge lists (results/after_close/frozen.md5): refreeze with evidence now
./start.sh deploy         # with private algos (a clone in backend/algo/private): their checks run with the new code of both first, and a failure leaves both as they are; fast-forward main (both), restart backend + frontend (with the pulled start.sh if it changed), /health; prints RESTART TO APPLY lines
git log --oneline origin/main..origin/<branch>   # before deploying: commits of the merged branch left behind (should be empty)
```

Running algos keep running across a deploy and reconnect. Restart those listed
as `RESTART TO APPLY` and those whose code changed. MCP servers keep the old
code: reopen the Claude app (⌘Q) or run `/mcp`.

## After the close

```bash
scripts/after_close.sh                 # once per trading day, 16:05+ (13:05+ on an early close); ~20-40 min
scripts/after_close.sh 2026-11-27      # a given day; FORCE=1 to rerun (reconcile adds a tally row each run)
cd backend && PYTHONDONTWRITEBYTECODE=1 ../.venv/bin/python -m backtest scorecard   # again after 20:00: saves after-hours fills
```

`after_close.sh` checks paper first (writes `ABORT.txt` otherwise), then saves
today's fills (IB keeps today's only), ORB's reconcile row, the bars of every
name top trade rate ranked and its own reconcile row on the books it read (`reconcile_ttr.txt`,
`--books-dir backtest/data/book_ttr`), the 5-second bars of its trade windows, the book
recorder's names and the recorded scans, gap continuation's reconcile row on those scans' bars
(`reconcile_gap.txt`), runs `scripts/pnl_check.py` (the scorecard vs each algo's own logged P&L; `CHECK` lines need a look) and
`scripts/algo_activity.py` (`activity.txt`: per algo the day's orders / fills / skips / errors, its top skips on a
day without a fill, and an IDLE line for an algo without a fill in 3 / 10 / 20 / 45 / 65 trading days by horizon) and, on a tick day,
`python -m backtest tickcheck <day>` (`tickcheck.txt`, ending with its exit status; a FAIL also
leaves `TICKCHECK_FAIL.txt`, `scripts/preflight.py` warns about it before the next open, and the
tick judges leave that day out). From the saved fills it also writes `fees.txt` (`backtest fees`
on the fixed and the tiered plan) and `execq.txt` (`backtest execq`: each order vs its arrival
quote, short sales by SSR state from the bars fetched in the earlier steps). A tick day the after-midnight `tick_close.sh` missed is converted in step 8 with the same
gzip -6 size report (`ticks_gzip.txt`).
Output: `backend/backtest/results/after_close/<day>/`. Run the scorecard again
after 20:00 so after-hours fills (soxl's stop, news) are saved: a day saved before its
after-hours close is flagged and its open lots are dropped from the trips.

```bash
curl -s 'localhost:8000/backtests/scorecard?day=2026-11-27' | jq '.data.rows[] | {algo, trades, net, fees, excluded, dropped}'
cd backend && ../.venv/bin/python -m backtest scorecard --window 10   # every algo over the last 10 saved days
```

Step 9 copies everything worth keeping to S3 (skipped until the bucket settings are in `.env`;
see [docs/data.md](data.md)), and `scripts/tick_close.sh` converts the closed tick days, converts the recorders' other finished days to
Parquet (`backtest data --parquet`, its line `data --parquet exit N`), runs
tickcheck again on the whole day just closed, after-hours included (`after_close/<day>/tickcheck_full.txt`), and syncs
once a day after midnight New York time (`ticks_close.txt` also counts the tick files converted). Check `after_close/<day>/s3_sync.txt` and `ticks_close.txt`:
a `FAILED` line is retried by the next run. Both run the whole sync, so `scripts/preflight.py`'s "S3 sync, newest run"
line judges the newest of them (an `s3_sync_retry.txt` run by hand included), not the newest `s3_sync.txt`.

End-to-end tests on paper trade under the algo's tag: list their fills'
`execId`s in `backend/backtest/data/executions/excluded.json`
(`[{"execId": "...", "reason": "..."}]`) so the scorecard leaves them out.

### Fee probe (paper)

```bash
.venv/bin/python scripts/fee_probe.py --maker SYM_A --taker SYM_B --dry-run   # guards only
.venv/bin/python scripts/fee_probe.py --maker SYM_A --taker SYM_B             # RTH; ~10 min with the resting BUY
```

Checks what IBKR charges against `app/core/orders/costs.py` on a few tagged (`probe:tiered`) paper round
trips. `--maker` is a liquid $20-100 stock: its BUY rests at the bid (an add, a rebate on Tiered).
`--taker` is a liquid stock under $2.50, round-tripped through the touch. It refuses unless the
backend is on paper with a DU account in RTH with live data, and unless neither symbol is held, an
algo's, or on the TOP_TRADE_RATE list. It ends flat and adds the fills to `excluded.json` itself.
Run it after a pricing change or a trading-hours change, then run `python -m backtest fees <day> --plan
tiered` on the saved day.

## Check the platform, the backup and the disk

```bash
.venv/bin/python scripts/preflight.py          # before a session: paper? IB up? algos and recorders running? dashboard? disk? backup?
.venv/bin/python scripts/verify_backup.py      # weekly: is everything a sync promises in the bucket?
.venv/bin/python scripts/disk_report.py        # weekly: data by tier, free disk, days until full
scripts/rotate_logs.sh --dry-run               # logs/*.log over 50 MB (MAX_MB) are gzipped and emptied
```

`preflight.py` prints `OK` / `WARN` / `FAIL` lines and exits 1 on a FAIL (not a paper account, IB
down, the portfolio missing held positions: restart the backend for a fresh IB session, disk
nearly full). A WARN needs a look: an algo not running, a recorder quiet for too long,
settings or code that need a restart (`scripts/restart_algos.py --stale` plans it), a dashboard that doesn't open
here or at its Tailscale address, a missing S3 setting, a default AWS profile that is the root user, a
sync with `FAILED` lines. `verify_backup.py` lists the bucket with the upload profile and exits 1
if a finished file or an archive is missing; a growing journal may differ in size (expected).
Their output is masked (account numbers, keys, e-mails, your home folder; the bucket shows as
`<bucket>`), so it can be pasted.

To restore after losing the disk, or to rehearse it once a year, into a scratch folder with an
admin profile (the upload user cannot read):

```bash
scripts/restore_from_s3.sh --dest ~/ibclient-restore --profile <admin-profile> --dry-run
scripts/restore_from_s3.sh --dest ~/ibclient-restore --profile <admin-profile> --only sensitive
```

It refuses a `--dest` inside the repo's `backend/`; copy what you need back by hand. A new bucket
and upload user: `scripts/aws_bootstrap.sh --bucket NAME --region R --profile <admin-profile>`
prints the commands, `--apply` runs them (see [docs/data.md](data.md)). All scripts:
[scripts/README.md](../scripts/README.md).

## Phone: notifications and the conversation

```bash
python backend/algo/tools/discord_notifier.py note "text"   # one note to #claude-updates
./start.sh remote                                           # a Claude Code session the Claude phone app drives
```

The Discord Notifier (start it from the Data recorders list) posts every fill,
an hourly highlight (04:00-20:59 ET, trading days) and alerts; webhooks in
`.env` (see `.env.example`). To make an already running Claude Code session
reachable from the phone, type `/remote-control <name>` in it; the session
then appears in the Claude app's Code tab. Keep the Mac awake
(`caffeinate -ims`).

## Backtests and research data

```bash
cd backend
python -m backtest run top_trade_rate --set STOP_VOL_MULT=2.0
python -m backtest sweep top_trade_rate --grid STOP_VOL_MULT=1.0,1.5,2.0 --grid sim.edge=0,0.1,0.2
python -m backtest reconcile orb --data backtest/data/orbtoday --fetch   # today's sim vs real ORB fills
python -m backtest exits fetch --days 2026-11-27                          # 5-s bars of top trade rate's trade windows
python -m backtest markout --days 2026-12-01,2026-12-02                   # each order vs the mid 5 s .. 15 min after its fill (after_close.sh fetches the quotes daily)
python -m backtest exits replay --days 2026-11-24,2026-11-25 --ladder be=0.05,lock=0.5:0.25,trail=1.5,w=0.5
python -m backtest fetch --scans 2026-11-27 --update --ext --quotes --data backtest/data/scans_bars   # --update: only from the last day already held
python -m backtest fetch --news AAPL,NVDA,TSLA     # IB keeps ~6 months of headlines: run at least monthly
python -m backtest edge                            # the book's measured edge, from the recordings
python -m backtest calibrate                       # simulated vs recorded books
```

The full command list with every option is in [CLAUDE.md](../CLAUDE.md)
(Development Commands) and [backend/backtest/README.md](../backend/backtest/README.md).
Research output and scripts live in `backend/backtest/results/`, which is
git-ignored: it exists only on the machine that ran the research, so a fresh
clone starts without it (it is created by your own runs). Scripts there are
saved as `*.py.txt`: copy one outside `backend/` as `.py` to run it. The live
backend reloads on a `.py` change under `backend/` except `algo/`, `tests/`,
`backtest/results/` and `backtest/data/` (`start.sh`'s `--reload-exclude`); a
backend started by hand with `fastapi dev` watches the whole project.

## Work from a second machine (laptop)

**One rule: only one machine runs the backend and the algos, and that machine
holds the TWS login.** IBKR streams market data to one session per username,
and each algo's ownership ledger lives on the machine it runs on. Two machines
logged in at once knock each other's data and sessions over.

**Option A (recommended): the main machine keeps running everything; the
laptop only develops.** Clone the repo, create the venv, run `pip install` and
`npm install`, and work in branches: `pytest` needs no IBKR. To reach the live
system use `./start.sh remote` (a Claude Code Remote Control session on the
main machine, driven from the laptop or phone), or SSH / screen sharing over
a private network such as Tailscale. Nothing on the main machine changes.

**Option B: the laptop takes over.** Stop every algo and the backend on the
main machine first (check there are no open positions or orders), copy the
state below, then start everything on the laptop only.

What a clone does **not** contain (all git-ignored):

| Item | Typical size | How to move it |
|---|---|---|
| `.env` (Discord webhooks, overrides) | tiny | Copy by hand or via a password manager; never commit it |
| `backend/backtest/data/` (1-minute bars, recorded books, scans, executions) | GBs | `rsync -a main:<repo>/backend/backtest/data/ backend/backtest/data/`. Fills IB keeps only for the current day and recorded books can't be re-fetched, so back this folder up |
| `backend/backtest/results/` (research output and scripts) | 100s of MB | `rsync -a`, same way |
| `backend/algo/logs/` (ownership ledgers `*.owned.json`, the option trade book, trade journals, run logs) | 100 MB | Option B only, after stopping every algo; never run the same ledgers on two machines |
| `backend/algo/private/` (your private algos) | small | Copy by hand or keep it in your own private repository |
| Claude Code memory, hooks and `.claude/settings.local.json` | small | Copy them if you use them. Claude's per-project memory folder is named after the project's full path, so keep the repo at the same path on both machines or rename the folder to match |

Laptop setup, once:

1. Install TWS or Gateway, log in to the **paper** account and apply the API
   settings from [step 3 of the setup guide](setup.md#3-tws--ib-gateway-settings).
2. Clone the repo (same path as on the main machine if you can), then
   `python3.15 -m venv .venv && source .venv/bin/activate`, `pip install -r
   requirements.txt -r requirements-dev.txt`, `cd frontend && npm install`.
3. Copy `.env` and, if you use them, `private/` and the data folders above.
4. Run `pytest` to confirm the checkout works; run `./start.sh start` only if
   this machine is the one that will run things.

Scheduled jobs created inside a Claude Code session (loops, crons) don't move
between machines: recreate them on the machine where you run Claude.

## Develop and test a change

After a change that touches everything at once (a major dependency or TWS upgrade), run the
[full platform check](full-check.md): `scripts/smoke.py` over every endpoint, a paper order round
trip, the dashboard and MCP checklists.

```bash
git fetch && git worktree add ../wt-<topic> -b <branch> origin/main   # never switch branches in the main checkout:
                                                                      # the live backend reloads from it
cd ../wt-<topic>
pytest                                                    # from the repo root (pytest.ini) or backend/
ruff check backend && ruff format --check backend
cd frontend && npm ci && npm run lint && npm run build
```

Live test on paper without touching the running platform: a second backend
on port 8001 with its own IB client id, and a dashboard on port 3000.

```bash
IB_CLIENT_ID=50 IB_MAX_MKT_LINES=5 fastapi run backend/main.py --port 8001
cd frontend && VITE_API_BASE_URL=http://localhost:8001 npx vite --port 3000 --strictPort
```

Run that frontend from the worktree's own `npm ci`, not a symlinked
`node_modules` (it rewrites the shared Vite cache and can blank the live
dashboard). A worktree backend reads the algo ledgers from its own
`backend/algo/logs/`, so it sees no running algos unless you copy their
`*.owned.json` / `*.pid` files in (read-only copies; never write into the main
checkout's `backend/algo/logs/`). Changes to orders or risk get a paper
end-to-end test on :8001 before their PR; add the test's fills to
`excluded.json`.

PRs:

```bash
git push -u origin <branch>
gh api repos/kevincong/ibclient/pulls -f title="..." -f head=<branch> -f base=main -F body=@pr.md --jq .html_url
```
