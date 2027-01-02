# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Algorithmic trading platform using IBKR (Interactive Brokers) with ib_async Python library.

## Tech Stack

**Backend:**
- FastAPI for REST API (its native OpenTelemetry tracing / metrics / logs off in `main.py`:
  nothing is exported, and with opentelemetry 1.46 fastapi 0.165.1's logging failed every request)
- ib_async 3.x for IBKR connectivity (IBKR's protobuf protocol: TWS / IB Gateway
  10.51 or newer, which IBKR requires from December 2026). It reports IB's numbers as
  `Decimal` (orders, fills, positions, bars) and unset values as `None`; services read
  them through `app/core/ib/ib_numbers.py` (`num` / `qty` / `has`, `bar_time` = a bar's
  UTC stamp in New York time) so responses stay floats as before. `order_tags.tagged`
  gives every order without a `tif` DAY (an empty one is refused, error 10052)
- Python 3.15, everywhere: the local `.venv`, CI and the Docker image (`ruff.toml` targets
  py315, `mypy.ini` 3.15; ruff formats `except (A, B):` as the 3.14+ `except A, B:`, so
  older interpreters can't import the code)

**Frontend:**
- React 19 + Vite, Tailwind CSS v4 (semantic theme tokens, dark default +
  light), TanStack Query (polling/mutations), lucide-react icons
- Live chart of the selected symbol from the backend's IBKR bars and quote
  (Lightweight Charts); the TradingView widget (exchange-delayed) is a toggle
- Node 22.12+ (Vite 8; `engines` in `frontend/package.json`; Node 20 is end of life);
  CI builds on 22, 24 and 26; `allowScripts` in `package.json` approves only fsevents'
  install script (npm 11.20+ warns about unapproved ones)

**MCP Server:**
- MCP server (mcp SDK 2.x `MCPServer`, stdio) for the Claude app and Claude
  Code, launched by them from `.mcp.json` / the Claude app config with
  `.venv/bin/python` (not by `start.sh`)
- Exposes trading operations as MCP tools (orders incl. bracket, cancel /
  cancel-all, open orders, order status, executions, P&L, quotes, positions,
  `get_status`; options: `analyze_option_regime`, `list_option_strategies`,
  `get_option_chain`, `get_option_quotes`, `preview_option_strategy` /
  `place_option_strategy`, `preview_option_order` / `place_option_order`,
  `get_option_positions`, `close_option_position`). It calls the services in-process with its own IB session on
  client id + `IB_CLIENT_ID_OFFSET` (default 100); several can run at once
  (one per Claude app window / Claude Code session), each taking the first
  free id of 101-110 (`IB_CLIENT_ID_POOL`; error 326 fails over immediately).
  Tool inputs are validated with the same pydantic request models as the REST
  API. Each tool is registered with `_reads(title)` or `_trades(title)`: MCP's hints, by which
  Claude's apps decide whether to ask first. `get_status` reports connection/client id, TWS's API `server_version` (as `/health`), live market data (it probes
  its own feed), session, and which algos run and which symbols they own;
  orders placed through MCP are tagged `manual:mcp` and never adopted by an
  algo
- MCP servers keep running the code that was checked out when they started:
  after pulling, merging or switching branches, quit and reopen the Claude app
  (⌘Q) or run `/mcp` in Claude Code
- Phone trading: `./start.sh remote` runs `claude --remote-control` in the
  project under `caffeinate`, so the Claude phone app drives a session on this
  Mac (nothing exposed to the internet)
- Dashboard on the phone: the Vite dev server proxies `/api` to the backend (`frontend/vite.config.js`;
  `src/lib/api.js` calls `/api` unless `VITE_API_BASE_URL` is set) and accepts `*.ts.net` hosts, so
  `tailscale serve --bg 5173` serves it to the tailnet's devices (docs/setup.md); never `tailscale funnel`

## Project Structure

```
backend/
  ├── app/             # FastAPI application code (api/ core/ models/ services/)
  ├── algo/            # Standalone trading algos (HTTP clients of the backend):
  │   │                #   only real algos (*_algo.py) live here
  │   ├── utils/          # what the algos and tools share
  │   │   ├── __init__.py    # re-exports the common names: `from utils import ...`
  │   │   ├── client.py      # BackendClient (async REST wrapper)
  │   │   ├── ledger.py      # OwnershipLedger (<key>.owned.json)
  │   │   ├── day_state.py   # DayState (<key>.day.json): once-a-day limits that survive a restart
  │   │   ├── runtime.py     # run_algo (stop / flatten signals), make_logger
  │   │   ├── market_hours.py # clock, session calendar, order_flags
  │   │   ├── indicators.py  # ema, rsi, book_imbalance
  │   │   └── run_logger.py  # per-run logs, pid markers, trade journal CSV
  │   ├── tools/          # programs that never trade, started like algos (they import `utils`)
  │   │   ├── book_recorder.py # non-trading: records Level 2 books (dashboard card)
  │   │   ├── quote_recorder.py # non-trading: records bid/ask in every session (dashboard card)
  │   │   ├── memory_recorder.py # non-trading, no IB: which processes hold the Mac's memory, by minute; daily Discord report, kept 3 days, never backed up (dashboard card)
  │   │   ├── tick_recorder.py # non-trading: records every quote change and trade of SPY/QQQ (tick-by-tick; finished days become Parquet via backtest/recordings/ticks.py when pyarrow is installed; after its own or the backend's restart it skips the ticks its files already hold)
  │   │   ├── scan_recorder.py # non-trading: records IB scanner results on trading days (dashboard card)
  │   │   └── discord_notifier.py # non-trading: fills / hourly highlights / alerts to Discord (dashboard card)
  │   ├── private/        # (git-ignored) your own algos + registry.json (`app/core/private_algos.py`; `"only": true` = the shipped trading algos disappear everywhere, an entry with a shipped key takes its place), never published; `PRIVATE_ALGOS=` in front of a command = without them
  │   ├── logs/           # (git-ignored) <key>_<ts>.log, <key>.pid, <key>.owned.json,
  │   │                   #   orb.day.json / gap_continuation.day.json (the day's one-shots),
  │   │                   #   <key>.console.log, top_trade_rate_journal.csv,
  │   │                   #   top_trade_rate_rank.csv (each scan's ranking), top_trade_rate_shadow.csv (the shadow ranking beside it),
  │   │                   #   top_trade_rate.open.json (open trades, for the journal),
  │   │                   #   option_regime.trades.json (the options algo's trade book)
  │   └── README.md       # Algo runbook: strategies, risk rules, on/off operations
  ├── agents/          # Trading agents: algos whose decisions Claude makes (README.md; in development, none runs):
  │                    #   desk.py (study news / review a position: prompts + tools), account.py (one account: every
  │                    #   limit, orders, stops, `guard()`, the agent's book), loop.py (one run: tools until a decision),
  │                    #   llm.py (every Claude call: price, daily cap `AGENT_DAILY_USD`, saved replies, simulated time),
  │                    #   journal.py, score.py (did its forecasts come true: price shown -> close of the last day, dividends in, less SPY), sec.py (8-K, 6-K and Schedule 13D filings as text; `SEC_USER_AGENT`, sent to www.sec.gov only), inbox.py (news still to be looked at), config.py (`TRADE_LIMITS`: paper only). A `Desk` decides once for all its accounts;
  │                    #   the model is never told which kind of account it trades (a test reads all it is shown). Needs
  │                    #   requirements-agents.txt; the backend imports it only inside the news second look and the news feed's SEC reader (the Docker image lacks the SDK)
  ├── backtest/        # Backtester: runs the algos on a simulated backend (README.md)
  ├── tests/           # pytest suite (no IBKR needed), by subject: strategies/ algo_shared/ orders/ market/
  │                    #   company/ server/ tools/ backtester/ agent_desk/ scripts/ research/; conftest.py, the two
  │                    #   baseline tests and baseline/ at the top. No __init__.py in them; test file names stay unique
  ├── main.py          # FastAPI entry point (lifespan, error handlers, middleware, routers)
  ├── mcp_server.py    # MCP server for the Claude app / Claude Code
  └── config.json      # IBKR connection settings
research/              # agents/ = the research team (roles in .claude/agents, its data copy and check_run.py, which refuses a run that breaks the rules; a run finds a new algo or improves one, `algo` in its run.json, on make_bars.py's copies; runs live in the git-ignored research/private/agents); judges, experiment registry (REGISTRY.md + check_registry.py), rules (README.md); judges/multiplicity.py = the t a PASS needs after the variants its dataset has seen (check_registry enforces it); a day span written `[days: SOURCE START..END = N]` is counted from the recordings by check_registry (trading / scans:CODE / dir:NAME)
frontend/              # React + Vite dashboard (see frontend/README.md)
docs/                  # setup.md (first-time guide), runbook.md (operating commands), api.md, mcp-server.md (the MCP server for its users: set-up, tools, limits), full-check.md (end-to-end check after big upgrades)
.github/workflows/     # CI: ruff, mypy, pytest, frontend lint + build + e2e:mock, Docker image build, gitleaks (history scan); wiki sync; clock-ahead.yml: weekly (Mon) pytest with the clock 45 days ahead (`TEST_CLOCK_SHIFT_DAYS`, tests/conftest.py), so a dated switch or a year the market calendar doesn't list fails weeks early
.github/                # issue forms, PR template, dependabot.yml
CONTRIBUTING.md SECURITY.md CODE_OF_CONDUCT.md   # community files
Dockerfile             # the backend API only (docs/setup.md, "Docker")
start.sh               # start | stop | restart backend + frontend (output in logs/); resume (algos a stop stopped); deploy; remote (phone)
scripts/               # operations tools (index: scripts/README.md): ci_check.sh (CI's gates locally, stops at the first failure), preflight.py (pre-open check), after_close.sh (daily data routine), tick_close.sh (tick days to Parquet + S3 sync, after midnight NY), verify_backup.py (bucket vs what a sync promises), restore_from_s3.sh, aws_bootstrap.sh, disk_report.py, rotate_logs.sh, pnl_check.py (scorecard vs algo logs), algo_activity.py (each algo's day from its run logs; top skips on a day without a fill; IDLE after 3 / 10 / 20 / 45 / 65 trading days without one, by horizon), trade_review.py (every closed trade and passed-over signal with what the stock did around it, into `backtest/data/review/`), fee_probe.py (tagged paper round trips: charged commissions vs the fee model; paper + RTH only), agent_smoke.py (the trading agents against the real things: setup and Claude access free, `--claude` one paid run, `--orders SYM` the whole workflow with paper orders), algo_smoke.py SYM (paper orders: the algos' own classes restart and close beside shares and stops placed by hand; run it for every change to their order, stop or restart code; `tests/scripts/test_algo_smoke_script.py` runs all of it on a fake IB behind the real backend), agent_scores.py (did the agent's forecasts come true, free), smoke.py (every API route against the live backend, `--orders SYM` a paper order round trip, `--session-orders SYM` outside RTH a far paper limit through the session's venue, accepted then cancelled; the automated part of docs/full-check.md), sync_wiki.py (repo markdown -> GitHub wiki, run by .github/workflows/wiki.yml), restart_algos.py (`--stale`: restarts the running algos whose code / run_env is stale, one at a time, each checked for current code, its owned symbols and its stops; plan only without `--yes`; paper only). Their output goes through backtest/redact.py: no account numbers, keys, e-mails or home paths
.mcp.json              # MCP server for Claude Code sessions in this repo
.env                   # Optional IB_* overrides (copy from .env.example)
```

## Development Commands

```bash
# Install dependencies (runtime / +dev tooling)
pip install -r requirements.txt
pip install -r requirements-dev.txt

# Run FastAPI development server
fastapi dev backend/main.py

# Start/stop backend + frontend (the MCP server is launched by Claude)
./start.sh start
./start.sh stop            # stops the algos too and saves which ran (logs/stopped_algos.txt)
./start.sh restart         # stop + start, then waits for /health (up to 90 s) and prints it, as deploy does
./start.sh resume          # start the algos the last stop stopped (start / restart / deploy never do; they say so)
./start.sh logs            # follow the servers' output (logs/backend.log, logs/frontend.log; previous start in *.prev.log)
./start.sh remote          # Claude Code Remote Control session for the phone
./start.sh deploy-check    # what a pull of origin/main would change; refuses ignored paths, symlinks, local edits to incoming files; names (FROZEN) incoming files listed in the local results/after_close/frozen.md5
scripts/after_close.sh     # after the close, once a day: saves fills (IB keeps today's only), reconcile, bars, P&L check (docs/runbook.md)
./start.sh deploy          # pick up merged PRs, also of the private algos' repository (backend/algo/private): deploy-check, the private checks with both new versions in temporary worktrees (a failure = neither moves), fast-forward main, restart (by the pulled start.sh if the pull changed it), check /health; lists running algos whose pinned run_env changed (restart them)

# CI's gates in one go (ruff check, format check, mypy, pytest, its coverage; --frontend adds npm ci, lint, build):
# stops at the first failure with its exit code; use it rather than chaining the commands through `| tail`
scripts/ci_check.sh

# Run the test suite (no IBKR needed: mocked backend + in-process ASGI); -n 4 = four tests at a time, as CI does
pytest -n 4

# What the tests don't run (CI fails under 90%, .coveragerc; lines and both ways of each branch count)
coverage run -m pytest -n 4 && coverage combine -q && coverage report --show-missing

# Type check (mypy.ini: the app, algo/utils, algo/tools and the data modules; the modules with known errors are listed
# there with ignore_errors and skipped; fix one and delete its section, never add one for new code)
mypy

# Lint / format (config in ruff.toml)
ruff check backend scripts research/judges research/agents research/check_registry.py   # as CI
ruff format backend scripts             # CI checks the format of these (research scripts keep their compact style)

# Frontend
cd frontend && npm run lint && npm run build
cd frontend && npm run e2e:mock   # Playwright against a SIMULATED backend (e2e-mock/): every dashboard button's exact request (requests.json, checked against the real routes by tests/server/test_dashboard_requests.py) and the error cases: refused.spec.js refuses every route the page uses (a new route must be added there, or named in that test with who uses it); sends nothing; in CI (Node 24)
cd frontend && npm run e2e   # Playwright against the RUNNING dashboard + backend (read-only; E2E_ORDERS=1 adds a paper order); not in CI

# Backtest (from backend/; see backend/backtest/README.md)
python -m backtest fetch --scanner --days 20      # bars from the running backend
python -m backtest fetch --data backtest/data/adj --symbols SPY,BIL --days 1 --daily "15 Y" --adjusted  # total-return daily bars
python -m backtest fetch --symbols SPY,QQQ --ext --quotes   # plus IB's real bid/ask bars (1min_bidask/): the simulator then quotes real spreads
python -m backtest fetch --data backtest/data/spyqqq1m --symbols QQQ --end 2016-11-24 --days 480   # resume a long fetch where it stopped (a stopped symbol prints this line and exits 1)
python -m backtest splits --data backtest/data/soxl_y0 --write   # later splits, found in the volumes IB divided (backtest/sources/splits.py) -> splits.json; a price filter on adjusted bars looks into the future: divide by splits.factors(volumes) first
python -m backtest run top_trade_rate --set STOP_VOL_MULT=2.0
python -m backtest sweep top_trade_rate --grid STOP_VOL_MULT=1.0,1.5,2.0 --grid sim.edge=0,0.1,0.2
python -m backtest edge                            # the book's real edge, from book_recorder.py recordings (+ median / trimmed / without the top-3 symbol-days)
python -m backtest calibrate                       # simulated vs recorded books, side by side (+ how many symbol-days the read floor left out; `--book backtest/data/book_ttr --min-reads 60` for ttr's own ~1-min watches)
python -m backtest spreads --data backtest/data/ext  # simulated vs recorded quoted spreads, by session window
python -m backtest daily tsmom --data backtest/data/xasset --split 2019-07-01   # daily-close strategy vs SPY and 60/40
python -m backtest fetch --data backtest/data/vix --daily "20 Y" --index VIX,VIX3M,VIX9D   # CBOE index closes as signals
python -m backtest fetch --futures MES,MGC,10Y   # futures: every contract's daily bars IB still has (expired ones ~2 years back), each market's back-adjusted series (backtest/sources/futures_data.py, backtest/data/futures/<ROOT>/)
python -m backtest.sources.futures_vendor download ES,GC   # spends Databento credit (DATABENTO_API_KEY): CME full-size history from 2010-06 into backtest/data/futures_databento/ (never commit it); futures_sim.py runs a daily multi-market rule on it
python -m backtest fetch --scans 2026-11-24 --ext   # bars for every name the Scan Recorder saved that day
python -m backtest fetch --news AAPL,NVDA,TSLA       # add headlines to backtest/data/news/<SYM>.jsonl (IB keeps ~6 months: run at least monthly)
python -m backtest daily vix_term --data backtest/data/vix --schedule daily --split 2019-07-01   # VIX/VIX3M timing of SPY
python -m backtest daily ew:members --data backtest/data/sp500px --universe backtest/data/sp500/components.csv --vs hold:SPY  # point-in-time S&P 500
python -m backtest scorecard                         # save today's fills (IB keeps today's only) to backtest/data/executions; every algo's real trades after commissions vs its expectation; an algo's lot closed by hand counts, marked so
python -m backtest scorecard --window 10            # each algo over the last 10 saved days (saved fills only): trades, net as billed, fees, net at Tiered, net per trade, positive days, worst day, open lots
python -m backtest reconcile orb --data backtest/data/orbtoday --fetch  # the pinned run_env (ORB's nine symbols) is the default --set; today's sim vs real fills; adds the day to backtest/results/reconcile_tally.csv (+ each trade to reconcile_trades.csv, mean entry gap split into timing = the sim entered at another moment and fill = real fill vs the sim's quote at the same second) and checks the totals against the algo's pre-registered expectation; `--books-dir backtest/data/book_ttr` (also `run` / `sweep`) serves the books the algo really read (<= 2 s old) instead of synthetic ones, and prints the share served
python -m backtest tickcheck 2026-11-30            # data quality of recorded tick days (default: the latest): order, crossed / locked quotes, regular-session coverage and gaps, non-positive values and prints outside the quote in the regular session (outside it: context stats); exit 1 on a FAIL; streams the day (~0.5 GB). Run before a tick judge reads a day; `after_close.sh` runs it on each tick day (preflight warns on a FAIL)
python -m backtest outages 2026-12-02             # when the backend had no IB connection (down incl. a hung TWS / off / unknown / data lost spans, regular-session minutes), from backtest/data/ib_events (app/core/ib/conn_events.py); a day the algos sat out reads here before a judge reads it; each IB session's ib_async request counts too (answered / timed out / refused / failed, throttling, IB error codes: `/health` `ib_runtime`, saved hourly, on a lost connection and on a stop, since they end with the session)
python -m backtest fundamentals                  # company figures (revenue, profit, cash, shares by filing day) from the SEC: 1.4 GB loaded and thrown away, ~2 min; nothing when unchanged; the old table stays if the new file is broken
python -m backtest short-interest                # FINRA's counts not loaded yet (all since 2017: ~80 s)
python -m backtest earnings                      # tonight's earnings calendar for 60 days, from IB's scanner through the backend
python -m backtest memory 2026-12-02 --at 00:15   # what held the machine's memory (Memory Recorder, backtest/data/sysmem): the tightest sample (or the one nearest --at), its processes by footprint with their lineage (pycharm>zsh>python = who started it) and command line
python -m backtest tickfeatures 2026-11-30 --out /tmp/tf   # one row per second of a tick day: quote, top-of-book imbalance, microprice, Lee-Ready flow, odd-lot volume, past returns + fwd_1/5/30/60 labels (bp); prints each feature's correlation with fwd_5 / fwd_30; streams the day (~0.3 GB)
python -m backtest markout --days 2026-12-01,2026-12-02   # each saved order vs the mid 5 s .. 15 min after its fill (bp, signed): markout (spread paid included), drift (after a mid known at the fill: arrival / the stop quote execq uses (not stale, mid within 0.5% of the fill) / the bar before) and what the fill paid, per owner x open / close (stop-filled closes apart) x session (never pooled); mean of the daily means and its t over days, not orders (>= 3 days; cells >= 10 orders); `markout fetch --days ...` adds the 5-s BID_ASK bars it needs (markout_5s/; ttr_5s/ read too)
python -m backtest fees 2026-11-30 --plan tiered   # a saved day's charged commissions vs app/core/orders/costs.py per order: by liquidity, price (< $2.50), session (RTH / EXT / OVERNIGHT), owner; on tiered the venue fee / rebate IB applied; e2e / probe fills apart
python -m backtest execq 2026-12-01              # each stock order's fills vs the arrival mid it was sent into (bp, half-spreads, $), by owner / liquidity / session, with the coverage (orders without an arrival quote; also by owner x leg, open / close from IB's realized P&L on the fill), and short sales by SEC Rule 201 state (restricted / not / unknown, from the saved bars, `--bars`); and each stop fill (saved `stopOrderType` / `stopPrice`, from 12-07) vs its stop level (bp past the stop, $), by owner and stop type, with the fill vs the quote streaming at the stop (half-spreads; a stale quote or one whose mid is > 0.5% off the fill is counted, not used)
python -m backtest data                          # the data catalogue (backtest/datasets.py): recording / market / derived / state tiers, sizes, what to back up; --plan lists the backup set (every tier but state). A new data folder or recorder needs a CATALOG entry
python -m backtest data --sync --dry-run       # S3 copy of everything backed up, finished days only: recordings/ and sensitive/ (+ memory/) per file, market/ and derived/ as one .tar.gz per set, rebuilt only when changed (TICK_S3_BUCKET / AWS_PROFILE / AWS_REGION in .env; upload-only profile, never deletes); after_close.sh step 9
python -m backtest exits fetch --days 2026-11-25    # 5-second BID_ASK + TRADES bars of each top_trade_rate trade window (to exit + 60 min) into backtest/data/ttr_5s (11 s pacing)
python -m backtest exits replay --days 2026-11-24,2026-11-25 --ladder be=0.05,lock=0.5:0.25,trail=1.5,w=0.5   # replay vs the real exits (validity), then a challenger exit ladder vs the shipped one: failure / give-back / capture / R
python -m backtest exits replay --days 2026-12-16 --baseline x5 --ladder be=0.05,lock=0.5:0.25,trail=1.5,w=0.75   # from 12-16 the algo runs X5: judge a challenger against it (default baseline: the pre-ladder exit)
```

`tests/algo_shared/test_algo_replay.py` replays every intraday algo (top trade rate, ORB, VWAP, gap, order flow's and SOXL/SOXS's old rules; order flow's new one: `tests/strategies/test_ofi_turn.py`) for one synthetic day and one half day (13:00 close) through the simulated backend and checks that it finishes without error, is flat by the close, tags its orders, books every trade consistently and is reproducible: a change to an algo, the client, the ledger, the broker simulation or the clock can't silently break a whole algo. `tests/algo_shared/test_algo_failures.py` runs them through days on which requests fail and the algo restarts (`sim.fail`, `sim.restarts`): nothing may be left behind. The daily algos have their own tests; SOXL's overnight rule is
replayed over 12 days, also with failures and restarts, in `tests/strategies/test_soxl_after_fall.py`. `tests/agent_desk/test_agents_workflow.py` does the same for the trading agents, from a piece of
news to a closed position, on the simulated market and through the real app over a fake IB.

`tests/test_refactor_baseline.py` compares what the platform does with `tests/baseline/*.json`: every trade and
order request of the intraday algos on the three synthetic days and of the daily ones (dual momentum, RSI, pairs,
month-end, low close) over five synthetic weeks, and every REST route's and MCP tool's input names. A change meant
to alter one rewrites them (`UPDATE_BASELINE=1 pytest backend/tests/test_refactor_baseline.py`); read the diff.

`tests/test_order_baseline.py` does the same for the orders of what that baseline doesn't reach (the current
order-flow, SOXL, top trade rate and news rules, options, the release reader and agent desk): it runs a scenario of
each part's own tests and compares every order sent with `tests/baseline/orders/`.

Tests write algo ledgers/logs to a temp dir (`conftest.py`): never let a test
write into the real `backend/algo/logs/` — a real algo would adopt the fake
positions on restart. `test_repo_hygiene.py` fails if git would commit a
symlink, or if the local-state folders (`backend/backtest/data`,
`backend/backtest/results`, `backend/algo/logs`) aren't ignored as links too:
a committed link at such a path makes `git pull` delete that folder's ignored
contents (PR #88 wiped the backtest data this way).

## Configuration

- Connection settings in `backend/config.json`
- Optional overrides in `.env` (copy from `.env.example`): `IB_MODE`
  (paper_trading | live_trading), `IB_HOST`, `IB_PORT`, `IB_CLIENT_ID`,
  `IB_CLIENT_ID_OFFSET`, `IB_CLIENT_ID_POOL`, `IB_PRICING` (the account's IBKR Pro
  commission plan, `fixed` default or `tiered`: `app/core/orders/costs.py` prices break-even stops,
  hedges and the backtester's fills with it; `scripts/preflight.py` warns when the last saved
  day's commissions look like the other plan), `IB_OVERNIGHT_VENUE` (where the algos'
  overnight orders and the backend's overnight closes / quick orders go, `app/core/orders/routing.py`:
  unset = `OVERNIGHT` until IBKR discontinues that venue on 2026-12-06 and rejects orders sent to
  it, `SMART` from then, by the clock at order time; `OVERNIGHT` / `SMART` pins it. From 12-06
  an outside-RTH SMART order placed 20:00-21:00 ET, the exchanges' pause, carries `includeEarly`
  so IBKR's EARLY session (IBEOS / Blue Ocean) trades it; `IB_INCLUDE_EARLY=0` turns that off), `IB_MAX_MKT_LINES` (streaming
  quote lines this process may hold: IBKR allows 100 per account across the
  backend, every MCP server and TWS's own windows; backend 50, MCP server 10;
  on error 101 the process stops at 5 below what it held for 15 min)
- IBKR connection via TWS/Gateway (login happens there, not in this app). The
  backend reconnects automatically if TWS/Gateway is down or restarts.
  `GET /health` reports `open_orders.unanswered_s` (how long TWS has left the open-order list unanswered, null when it
  answers: closing one position is refused meanwhile, cancel-all and close-all still work; the Discord notifier alerts after 2 min, `preflight.py`
  fails), `ib_connected`, `ib_server_connected`, `mode` (paper_trading when every account
  TWS is logged in to is a paper one, `DU...`, else live_trading; null until connected; not the config
  section, which only warns in backend.log when it disagrees),
  `client_id`, `server_version` (TWS's API version: IBKR's `includeEarly`, which overnight orders
  placed 20:00-21:00 ET carry, needs 228 = TWS 10.53; `scripts/preflight.py` fails below it and the Discord notifier alerts), the
  market `session` and `ny_time`, `market_data`, and while
  disconnected `connect_error` (the IB error that refused the last attempt with a
  hint, e.g. 10141 = accept the paper-trading disclaimer in TWS; 502 = TWS not
  running / API off; 326 = every client id in use; a refused socket, which has no IB code,
  = not running, waiting for a login after its restart, or API off; `scripts/preflight.py` prints it,
  the dashboard's not-connected banner shows it, and MCP `get_status` reports the MCP
  server's own as `connection.connect_error`), and `ib_runtime` (MCP `get_status` reports
  the MCP server's own session's): ib_async's own counts
  on the current IB session (`IB.runtimeState()`, from its connect, `since`): requests
  by how they ended (answered / refused / failed / timed_out / abandoned /
  disconnected, `waiting` now), `throttling` (ib_async holding requests to IB's pacing),
  the `streams` IB holds for us (`market_data` should equal `market_data.lines.used`),
  and IB's error / warning codes with counts (less IB's routine end-of-scan error 162, "API scanner subscription cancelled", ~200 an hour, counted apart as `routine` and not logged)
- Many API clients on one TWS login are fine (backend, MCP servers). What
  hurts is a second *login* on the same IBKR username (typically the IBKR
  mobile app or the web portal): IBKR streams market data to one session at a
  time and a paper login borrows the live login's data, so TWS silently falls
  back to delayed/frozen quotes (error 10197, or just `delayed` data), and
  while that login stays signed in IB refuses historical data and the scanner
  (error 162 / warning 165 "Trading TWS session is connected from a different
  IP address") — even after it stops pulling quotes. `ib_connection` tracks
  this (`market_data_live`, `data_lost_reasons` = quotes / historical). A
  10197 flags the feed only on SPY's own live request; any other 10197 is a
  hint (IB also sends one ~10 s after some cancels) that triggers an
  immediate fresh-SPY confirmation probe (`data_feed.confirm_suspect`, at
  most one per 15 s); 162/165 with the "different IP address" text flag at
  once. `services/market/data_feed.py` also probes it with a fresh SPY quote + small SPY history
  (startup, then every 15 s while lost / 60 s while live / 5 min while TWS has lost IB's servers, from `/health` and
  MCP `get_status`). A delayed SPY quote only counts if it carries prices
  (between sessions IB labels empty quotes `delayed`). Recovery = a fresh
  probe with no competing signal; pooled subscriptions are then dropped and
  re-requested (a 10197-rejected `reqMktData` isn't reliably resumed).
  `/health` reports `market_data.live/competing_since/blocked` (`live` is
  also false while TWS is down, `blocked: ["tws"]`, connected but not answering
  (two missed `reqCurrentTime` heartbeats of the probe, 5 s each: a hung TWS keeps its socket
  open), `["tws_unresponsive"]`, or cut off from IB's servers, `["ib_server"]`; the dashboard then shows a disconnected banner,
  not the competing-login one); quotes carry
  `data_type` and `live`. Algos call `BackendClient.market_data_live()` before
  every entry and before acting on software stops, and pause while it's
  false. The fix for users: *Log Out* of the mobile app (closing it isn't
  enough), or give the phone its own IBKR username

## Backend Layout (`backend/app/`)

- `core/`, in `ib/` (the session and what is read through it), `orders/`, `market/` (pure market logic) and
  `company/`, the rest at the top: `paths` (where the repository's folders are: code that reads or writes a file takes its location from
  here, never by counting folders up from `__file__`), `ib_connection` (single IB session + auto-reconnect, client-id
  pool, `ib_request` timeout wrapper — every IB request goes through it,
  timeout → 504; tracks TWS↔IB server connectivity codes 1100/1101/1102 (on 1101, "data
  lost", IB has dropped every subscription: the stream pools cancel theirs, which clears
  ib_async's record of them, and ask IB again on the next read) and
  the live-data state; `order_ib()` refuses new orders, 503, while the servers
  are unreachable, before a close cancels any stop — cancels still go out; order rows read
  TWS-owned fields such as the OCA group TWS renamed from ib_async's `trade.serverOrder`), `market_data` (shared,
  ref-counted market-data/depth subscriptions per conId with a short linger,
  `drop_idle`/`drop_all`; a stream ib_async 3 ends on an IB error (`streamErrorEvent`, e.g. 354
  not subscribed, 10089, 309, 101) is forgotten at once without a cancel, its line freed and
  its Ticker never handed out again; stock and option quotes share one line budget,
  `IB_MAX_MKT_LINES`: at it the longest-idle lingering line is cancelled to
  make room, and if every line is in use the request waits up to 5 s, then
  fails with a 503 rather than asking IB for line 101 (`/health`
  `market_data.lines` reports used / limit) — never call `reqMktData`/`reqMktDepth` directly:
  ib_async clobbers reqIds on overlapping requests and tickers keep stale
  values after cancel; IB allows 3 concurrent depth requests and rejects more
  with error 309 — books have their own budget (`IB_MAX_DEPTH_LINES`, 3; after a 309 with fewer held here,
  i.e. another client or TWS window holds the rest, it stays at the books held for 60 s, `DEPTH_BACKOFF`,
  instead of asking IB on every poll, doubling to 15 min while each re-probe is refused, one warning per episode;
  `/health` `market_data.depth_lines` with `refusals` / `backoff_s`, back to 0 / 60 once a re-probe goes a minute unrefused): at it
  a book nobody has read for 3 s (`DEPTH_MIN_IDLE`, above the algos' 1-2 s
  polls) is given up for the new one, else the request waits up to 5 s and fails
  with a 503 —, and `get_depth` drops a subscription with an empty book so the
  next poll asks again), `polling` (`poll_until`), `price_ticks` (`round_to_tick`:
  every order price is snapped to $0.01 at or above $1 and $0.0001 below),
  `contracts` (qualified stock + option contract cache, with each option's
  IB market rule; futures chains by market, once a day, and futures by conId), `futures` (pure: the
  futures markets' table with what IB's contract details lack: sector, delivery, months held, roll rule;
  `active_contract` = the contract held on a day, the next from its roll day; `globex_open`),
  `option_math` / `trend_regime` / `option_strategies` (pure
  options pricing, regime classification and strategy catalog), `market_calendar`
  (RTH/EXT/OVERNIGHT/CLOSED with NYSE holidays and early closes,
  `session_end`, and `close_shifted` so close-anchored times like a 15:55
  flatten become 12:55 on a 13:00 early close; shared with the algos),
  `trade_flow` (pure Lee-Ready classification and time-of-day RVOL math),
  `order_tags` (per-request IB `orderRef`, see below), `errors` (typed
  errors), `config`
- `services/`, in `orders/`, `market/`, `company/` and `algos/` (`account_service` at the top): `market_service` owns all market data (price/quote/depth/
  history/shortable/flow/RVOL/contract info); `order_service` only
  places/tracks orders (TWS's open-order list only through `all_open_orders`, one
  request at a time, each sent fresh (an answer lost by TWS, e.g. as its server link drops, is stopped being
  expected after 30 s of silence while TWS answers otherwise: ib_async handed each later answer to the lost request,
  for 7 h on 2026-12-31): a caller that has just cancelled needs a
  list newer than its cancel, and ib_async 3 would join it to one in flight; `GET /orders/open` and every
  close read it fresh and answer 503 / 504 when TWS doesn't, never the cache, which misses other clients'
  orders placed since the last read (close-all, the kill switch, reads it again before each position and once a read fails closes the positions the
  cache shows no other client's order on and refuses the rest, `Refused`; it re-reads the positions after each pass, up to 3, for
  ones an algo opened meanwhile (the algos keep running) and reports what is left, `Residual`); a quick order against a position cancels its resting exits first,
  as a close does, under the same lock); `position_service` closes positions (one close at a time per contract,
  `close_lock`, so two closes of one position can't both sell it; one within 2 s of a fill in the stock waits until
  TWS's position list, which can miss a fill that long, shows it (`POSITIONS_LAG_S`); first cancels this process's
  working orders on the contract: the exit side — e.g. protective stops, an earlier close; one already being
  cancelled is only waited for, IB refuses a second cancel, 10148 — and the same side, e.g. a partly
  filled entry whose remainder would reopen it unprotected; a cancel IB hasn't confirmed within 3 s
  refuses the close, 503, since the stop could still fill; then sizes the order from the position as it
  stands now; refused with a 400 while another client's exit-side order works,
  since our cancel can't remove it; then RTH market order, otherwise a marketable limit off bid/ask,
  routed to `OVERNIGHT` in the overnight session; whole shares only; then waits up to 2 s for IB's verdict
  (`services/orders/order_verdict.py`): an order IB ended without a fill is a 400, not a "sent", so the algo puts its
  stop back or retries instead of forgetting a position still held; close-all waits once, after its last close;
  option closes and quick orders against a position do the same);
  `account_service`, `news_service`, `watchlist_service`; `algo_service`
  (algo registry, running state, run-log summaries, start/stop, owned
  symbols); `backtest_service` (reads `backtest/results/`, serves the bars
  behind a trade, launches `python -m backtest` detached); `data_feed` (competing-session probe, and the `market_data` status
  block shared by `/health` and MCP `get_status`)
- `api/`: thin routes. Every response is `{"success": true, "data": ...}`;
  requests are answered only for the host names in `API_ALLOWED_HOSTS` (default localhost, 127.0.0.1,
  [::1], `*.ts.net`; else 400: DNS rebinding) and a POST / PUT / DELETE carrying another site's `Origin`
  is a 403 before any route runs (a page in the browser can't cancel-all or close positions; programs
  send no Origin), `app/core/request_guard.py`;
  errors are `{"success": false, "detail": ...}` with the status from the
  service's typed error (400 bad request, 404 not found, 422 validation with a
  string `detail` plus `errors` list, 503 not connected / no market data,
  504 IB timeout, 500 otherwise). Order `action` must be BUY/SELL
  (case-insensitive) and symbols are upper-cased at the API boundary
- Resent POSTs: a POST with an `X-Request-Id` seen on the same path in the last 15 min gets that
  request's stored answer and doesn't run again (`app/core/idempotency.py`; the first runs in its own
  task, so a client that timed out doesn't cancel it); an unknown id sent with `X-Request-Retry: 1`
  is a 409 and runs nothing
- Order tags: a middleware puts the request's `X-Order-Ref` header in a
  context variable and the services stamp it on every order they place (MCP
  tools set `manual:mcp`). Open orders and executions return `orderRef`
- Allocator (`app/core/allocator.py` the rules, `services/algos/allocator_service.py` data + settings, `GET /allocator/`, `POST /allocator/settings`,
  `GET /allocator/size/{key}`): what every trading algo multiplies its usual size by, `BackendClient.size_today()`, asked once a day at the first
  purchase (no answer = 1 that day; never for an exit or stop; a hard cap never rises with it; the agents in `agents/account.py`). By the market's state (VIX, VIX / VIX3M before
  the open: x 0.5 / 1 / 1.5 / 1.5) and by risk (monthly, one over the sd of 126 sessions), BOTH OFF until the owner switches them on,
  within bounds and a ceiling. Every algo has a line in `DECIDED`: it follows a part, or the reason why not (by state only the two rebound
  algos, and even there it is not proven: no better than chance at equal risk; one that trades both ways or buys and sells options needs a test for each side); the owner's boxes
  overrule it. A new algo needs that line and one call. Every setting on the dashboard's Allocator card, kept in `backtest/data/allocator/`
  (`settings.json`, every change with who and why in `changes.jsonl`, the sizes given by day and under `would` those both parts on would give, the paper record while off; backed up). More for recent winners was
  tested and lost. The simulator answers with the settings as shipped
- Day loss limit of the whole account (`app/core/orders/day_loss.py`, `IB_DAY_LOSS_PCT`, 3% of what the day began with, 0 = off): IB's daily P&L,
  open positions included, read every 10 s by the backend (`services/orders/day_loss_watch`), past the limit for 60 s (IB's figure dips
  at fills). Then on a live account `day_loss.refuse_new` answers 403 to market, limit, on-close, bracket, quick and option orders that
  do more than reduce what is held, until the next trading day (from 20:30, when IB's figure has turned); closes, stops and
  trails never ask it. Paper: a warning only (`/health` `day_loss`, banner, Discord) unless `IB_DAY_LOSS_BLOCK_PAPER=1`. Kept in `logs/day_loss.json`, which the MCP servers
  read too. A new function that sends an order must call it or be listed in `tests/orders/test_day_loss.py`
- Agents are paper only: an algo whose trades a language model decides has a key starting `agent_`, and
  `order_ib()`, which every new order passes, answers its orders with a 403 unless every account TWS is
  logged in to is a paper one (`order_tags.paper_only`); Start refuses it the same way. No setting lifts it:
  an agent goes live by being added to `order_tags.LIVE_AGENTS` (empty) in a reviewed change, one by one.
  `tests/orders/test_paper_only.py` fails on a function that sends an order without `order_ib()`

## Core Features

**Backend API:**
- Account profile, portfolio and P&L (`GET /account/pnl`: daily / unrealized /
  realized per account; IB's stream is replaced every 10 min: one open since the evening
  before left out every position opened that day)
- Order placement with multiple types (market, limit, stop, trailing stop)
  - Limit orders accept `outside_rth`, `tif`, `exchange` (e.g. `OVERNIGHT`),
    `wait_fill`, and `oca_group` / `oca_type` to join an OCA group
  - Stop / trailing-stop orders accept `tif` (e.g. `GTC`) and `outside_rth`;
    a stop with `limit_price` is a stop-limit (STP LMT), the only stop IB works
    in extended hours (it ignores `outside_rth` on a plain stop, warning 2109)
  - On-close orders (`POST /orders/on-close`, `BackendClient.place_on_close`): market-on-close
    (MOC), or limit-on-close (LOC) with `limit_price`: the closing auction, no spread paid; the
    exchanges stop taking them before the close (NYSE 15:50, Nasdaq 15:55), IB refuses a late one;
    `oca_group` / `oca_type` join the position's protective stop (the first to fill cancels the
    other; type 3 by default, reduce without block: IB rejects an on-close order in a blocking group, 1 / 2,
    "Invalid OCA handling method", paper-tested 12-14, and a group's orders share one type, so the stop is
    placed with type 3 too); no arrival quote (benchmark = the close). Paper-tested 12-08: IB holds one placed outside
    RTH for the session (warning 399). The backtester fills them in the auction (Backtesting, Broker)
  - Bracket orders (`POST /orders/bracket`): limit entry + stop-loss + optional
    take-profit submitted atomically (children go live on entry fill, OCA);
    `wait_fill` blocks on the entry like limit orders. 1 s after the entry fills, an exit TWS left smaller
    than the fill (a fill in parts: SNDK 12-22, stop 10 of 17) is resized (`services/orders/bracket_exits.py`). The exits end with
    the day like the entry unless `exit_tif` is `GTC` (`enter_with_stop(..., overnight=True)`): needed for a position held
    overnight, and then to be cancelled by whoever ends it. Optional broker-side
    exit management: `oca_type` (explicit OCA type for the exit legs, e.g. 2 =
    reduce the others on fill) and `stop_adjust_trigger_price` /
    `stop_adjust_stop_price` / `stop_adjust_trailing_amount` (IB adjustable
    stop: at the trigger IB moves the stop, or converts it to a $-trail).
    TWS resizes attached children to the parent's quantity and renames
    bracket OCA groups, so a *partial* take-profit is a separate limit order
    joining the stop's group as reported by `GET /orders/{id}` (`ocaGroup`)
  - Closing a fractional position closes the whole shares and reports
    `fractionalRemainder` (IB rejects fractional API orders, error 10243); a
    fraction-only position is a 400, left untouched
- Order tracking: open orders (`GET /orders/open`), one order's status /
  fills / rejection messages (`GET /orders/{order_id}`, which also carries an
  adjustable stop's `triggerPrice` / `adjustedStopPrice` / `adjustedOrderType` /
  `adjustedTrailingAmount`; one that finished before the last reconnect to TWS has no status report
  any more: its fills come from `filledQuantity` and its executions, `order_service._progress`), today's executions
  with commissions and the fill's `liquidity` (`add` / `remove` / `routed`, IB's
  `lastLiquidity`: what a fill costs on Tiered; saved with the day's fills, and
  `scripts/preflight.py` prints the mix) and its order's arrival quote
  (`arrivalBid` / `arrivalAsk` / `arrivalAgeS` / `arrivalSource`, `app/core/orders/arrivals.py`: the
  bid / ask streaming when this backend sent a stock market or limit order (`quote`: its
  market-data line; `depth`: without one, the top of its open Level 2 book, e.g. order flow's), the
  bracket entry included, its children not; read from a line already open,
  never requested, so null when the symbol wasn't streaming, for other
  clients' orders without a saved line; kept in memory and appended to
  `backtest/data/arrivals/<day>.jsonl` (a recording), so a backend reload or restart doesn't
  lose them; also on `GET /orders/{id}`;
  saved with the day's fills, and a later save without it keeps it), and on a stock stop fill
  (STP / STP LMT / TRAIL / TRAIL LIMIT, and FIX PEGGED = an adjustable stop IB converted to a trail; by the
  order type TWS reports: it echoes `adjustedOrderType` as the text 'None' on every order)
  `stopOrderType` / `stopPrice` / `stopBid` / `stopAsk` / `stopQuoteAgeS` (`app/core/orders/stop_fills.py`:
  the stop level TWS last reported before the fill, a trail's ratcheted `trailStopPrice`, and the
  bid / ask already streaming then, never requested; kept per execution (its first row: IB re-sends executions
  it already reported, e.g. after a reconnect, when another quote streams), appended to
  `backtest/data/stopfills/<day>.jsonl` (a recording) and saved with the day's fills like the
  arrivals; slippage = side x (stop - fill))
  (`GET /orders/executions`; backend.log keeps live fills and IB's correction warnings, not ib_async's
  line per execution IB re-sends to answer each request), cancel by id
  (`POST /orders/cancel/{order_id}`: this process's own orders only — IB ids
  are per client and IB refuses, error 10147, a cancel of another client's
  order while it keeps working, so a TWS / MCP-server order is a 400 naming
  its client), and a global kill switch
  (`POST /orders/cancel-all`)
- Positions with single and bulk exit. `/positions/` and `/account/portfolio` answer 503 while
  TWS's position list holds something its portfolio stream hasn't reported (after TWS restarted
  itself on 12-04 the reconnected session got positions but no portfolio rows: `[]` read as flat,
  and a restarted algo's ledger shrank to it). A gap younger than 2 s is a fresh fill whose row is on its
  way (12-07: ~1 s): the read waits for it (polled) instead of refusing; after 10 s the backend re-requests the account
  updates (at most once a minute). `/health` `portfolio` reports it (`synced`, `missing`, `missing_s`,
  `resyncs`; reading it also starts a due re-request), the Discord notifier alerts after 30 s and
  `scripts/preflight.py` fails while it lasts
- Hedge suggestions (`GET /positions/hedge/{symbol}?quantity=` signed,
  `services/orders/hedge_service.py`, math in `core/orders/hedge_math.py`; 1 Y daily bars
  cached 10 min): a stop 2 x ATR(14) away with its max loss, the one-day 95%
  loss, and a market hedge in VOO / IYW sized by 1-year beta with the share
  of the variance it removes (correlation squared) and its commissions. VOO /
  IYW, not SPY / QQQ / QQQM: the algos trade those, and IB nets an account's
  shares, so a manual SPY short would offset an algo's fills and shrink its
  ledger
- Market data: current price (`GET /market/price/{symbol}`: mid or last
  trade, falling back to the latest 1-min bar close, extended hours included,
  and only then to IB's close tick, which between sessions can be a session
  stale), live bid/ask quote (`GET /market/quote/{symbol}`:
  `bid`/`ask`/`last`/`spread_pct`/`data_type`/`live`, and `bid_size`/`ask_size` = the shares at the
  touch, beside a price only (an L1 imbalance / microprice without a depth line); `data_type` is `none`
  when IB sent no prices, though `last` may still be a bar close; that
  fallback close is cached 60 s per contract so polling stays within IB's
  history pacing, and skipped while TWS has lost IB's servers), historical bars
  (`GET /market/history/{symbol}`; IB not answering within 30 s is a 504, and while TWS has lost IB's servers bars, ticks, RVOL and flow are a 503 at once (`ib_connection.history_ib`), not an empty
  list, which means IB has no bars; so is a contract lookup not yet cached (`server_ib`: a quote / price / order of a new
  symbol, an option or index lookup), which IB's servers answer; optional `end` = ISO date / datetime, New
  York time, to page back; without `use_rth` intraday bars include extended hours, daily and longer ones
  are the regular session's (`close` = 16:00, not the last after-hours trade); `adjusted=true` = IB `ADJUSTED_LAST` bars, back-adjusted
  for dividends and splits so close-to-close is total return — TRADES bars leave
  dividends out, e.g. BIL looks flat — ending now, so not with `end`; `index=CBOE`
  = the symbol is an index such as VIX / VIX3M / VIX9D / SPX: TRADES bars, no
  volume, not tradable; `quotes=true` = IB `BID_ASK` bars: open / close = the
  bar's average bid / ask), Level 2 depth (`GET /market/depth/{symbol}`,
  needs an IBKR depth subscription such as ArcaBook or TotalView; a new
  subscription can take up to 3.5 s while its rows arrive in bursts, then reads are instant;
  `age_s` = seconds since IB last changed one of the book's rows (`market_depth.book_age`: only updates
  carrying depth ticks count, the ticker being shared with the quote line), so a frozen feed shows;
  `GET /market/depth/active` lists the books streaming now with each reader's `X-Order-Ref` and
  seconds since its last read, and `?peek=true` returns a streaming book only (404 otherwise)
  with each level's exchange, spread, imbalance and microprice: it never subscribes nor counts as
  a read, so it can't take one of the 3 lines or keep an abandoned book alive; the imbalance math
  is `app/core/market/order_book.py`, which `utils.indicators` re-exports for the algos)
- Order flow: `GET /market/flow/{symbol}?seconds=60` — buy- vs sell-initiated
  volume (Lee-Ready: quote rule against the prevailing bid/ask, tick test as
  fallback) from IB historical TRADES + BID_ASK ticks, unreported prints
  excluded; Level 1 data only. One request covers at most 1000 trades (~15 s
  on a mega-cap mid-session; `span_s` reports the coverage); cached 5 s.
  `anchor=last` ends the window at the last trade (closed markets)
- Ticks: `GET /market/ticks/{symbol}?since=` — IB tick-by-tick quotes and
  trades (`core/ib/tick_stream.py`), buffered 50,000 per symbol with a running
  `seq` (`dropped` > 0 = the reader fell behind); the first call starts the
  stream, 60 s without a read cancels it. IB allows 5 tick-by-tick requests per
  account (error 10190) and a symbol takes 2, so at most 2 symbols
  (`IB_MAX_TICK_STREAMS`, 4), else 503. Read by the Tick Recorder
- Relative volume: `GET /market/rvol/{symbol}` — today's volume so far vs the
  average up to the same time of day over the prior sessions of the last week
  (1-min RTH bars; `use_rth=false` includes extended hours); cached 60 s
- Short sale restriction: `GET /market/ssr/{symbol}` — SEC Rule 201 state (`app/core/market/ssr.py`)
  today, or on the next trading day while the market is shut (`day`): `restricted` (null =
  unknown: a missing daily bar, today's included once the regular session opened),
  `carried_over` (the last session fell to <= 90% of the close before it), `triggered_today`
  (also restricts the next trading day), `prev_close`, `trigger_price`, `today_low`; from IB's
  regular-session daily bars (consolidated: the listing market's trigger can differ by cents);
  cached 60 s. `backtest.performance.execq.SsrBook` applies the same rule to saved bars (a test pins it).
  Algos read it with `BackendClient.ssr(symbol)`: True / False, None when unknown or the backend
  can't be asked (treat None as restricted); the simulator serves it from its own bars at sim time
  (`SsrBook`: prior sessions + today's finished minutes; only `restricted` / `day` filled), so a
  gate on it backtests as it would run
- Contract facts: `GET /market/contract/{symbol}` returns `stockType`
  (COMMON / ETF / ADR ...), `industry` / `category` / `subcategory`,
  `primaryExchange` and `longName` (cached per symbol)
- Company figures (`GET /fundamentals/{symbol}?as_of=&quarters=`, `services/company/fundamentals_service.py`, rules in
  `core/company/fundamentals.py`): what a company had reported to the SEC before a day opened (default today): latest quarter,
  the same a year ago, four quarters, balance sheet, growth, the last quarters. The FILING day decides, never the
  quarter's end, so a backtest sees no result early; the simulator serves the figures filed before the simulated day.
  From the SEC's nightly file of all companies (free; `SEC_USER_AGENT`), kept as `backtest/data/fundamentals/facts.parquet`
  by `python -m backtest fundamentals` (`after_close.sh` step 8a; `GET /fundamentals/` says how fresh). Algos:
  `BackendClient.fundamentals(symbol)`, None = unknown; MCP `get_fundamentals`. Not in it: funds, delisted companies
  (studies of past years see survivors only), estimates, an earnings calendar. Share counts are as reported on their day,
  not adjusted for later splits
- Short interest (`GET /short-interest/{symbol}`, `services/company/short_interest_service.py`): FINRA's counts, twice a month
  since 2017-12-29, dead stocks included; `python -m backtest short-interest` loads the missing ones into
  `backtest/data/short_interest/` (a file a count). Known from the tenth weekday after the settlement day (FINRA publishes
  after about seven); older than 45 days isn't answered; `change` is None across a split (FINRA's marker). Earnings dates (`GET /earnings/{symbol}`, `GET /earnings/?days=7`, `services/company/earnings_service.py`):
  the scanner's own calendar (Wall Street Horizon; IB refuses the calendar itself), read day by day through its
  `nextEarningsDateTimeAbove / Below` filters by `python -m backtest earnings` into `backtest/data/earnings/<day>.parquet`,
  a recording: IB keeps no history, and dates move. IB allows that scan at some times and not at others ("not allowed"): then nothing is saved, run it
  again later. Both in `after_close.sh` step 8b, `BackendClient.short_interest` /
  `next_earnings`, MCP `get_short_interest` / `get_earnings`, and the simulator, as known before the simulated day
- Futures, read only (`/futures/*`, `services/market/futures_service.py`, `core/market/futures.py`): the markets table
  (`/futures/markets`: 13 CME micros, 9 of them the trend plan's core), each market's live contracts from IB's
  contract details (`contracts.future_chain`, once a day; micro silver is IB symbol SI, class SIL), the
  contract to hold today and its roll day (`/futures/active/{root}`: 5 business days before the last trade
  date, physically delivered metals 3 before first notice), a contract's bars and quote by conId, and the
  account's futures positions. No futures orders, and close-all / the kill switch know stock only. IB serves
  the live contracts' daily bars, its continuous series ~3-4 years back and no expired 2020 contract (probed
  12-27); quotes need the account's CME real-time data (error 354 without it)
- Options (`/options/*`, `services/market/option_service.py`):
  - Chain (`GET /options/chain/{symbol}`: SMART expirations + strikes of the
    symbol's own trading class, cached 1 h; `?expiry=` = that expiration's own strikes, not the
    union of every expiration's) and quotes (`GET
    /options/quotes/{symbol}?expiry=&right=&strikes=&around=`: bid/ask/mid,
    IV, delta/gamma/theta/vega from IB model greeks, Black-Scholes fallback
    marked `greeks_source: model`). Option tickers use their own pool
    (`market_data.option_data`, no generic ticks, 5 s linger) and are
    snapshotted 24 at a time to spare IB's ~100 market-data lines
  - Regime (`GET /options/regime/{symbol}`, `core/market/trend_regime.py`, cached
    10 min): 1 Y of daily bars → trend `strong_uptrend` / `uptrend` / `range` /
    `downtrend` / `strong_downtrend` (close vs EMA20/50, EMA20 slope, ADX ≥ 25
    strong, ≥ 18 moderate), volatility `low` / `normal` / `high` from IV rank
    (IB `OPTION_IMPLIED_VOLATILITY` history, a daily print over 2.5x (or under 1/2.5) the median of
    the 10 before it dropped as bad, `indicators.iv_bad_prints`; realized-vol rank fallback), and
    `squeeze` (range with HV10/HV60 < 0.7)
  - Strategies (`core/market/option_strategies.py`, `GET /options/strategies`):
    catalog with legs by target |delta| and DTE — long call/put, bull/bear
    call/put verticals, iron condor, iron butterfly, long straddle/strangle,
    call/put calendar, cash-secured put, and for shares already held
    (`with_shares`) covered call, protective put, collar, and protective call
    for shares held short (`shares_side=-1`) — plus the trend ×
    volatility `PLAYBOOK` (cheap premium → buy, rich → sell; trend picks the
    side) and `HOLDER_PLAYBOOK` (what to do with shares held:
    `recommendation.with_shares`). `GET /options/recommend/{symbol}` and
    `strategy: "auto"` use it
  - Build/price (`POST /options/strategy/preview`, `POST
    /options/order/preview`): expiry by target DTE, candidate strikes by
    Black-Scholes delta at current IV (screened again at the quoted options' median IV when
    that is more than 50% off), then strikes by quoted delta; returns
    signed `net_mid` / `net_natural` (+ debit, - credit), position greeks and
    `risk` (`core/market/option_math.risk_profile`: P/L at the earliest expiry, later
    legs valued with Black-Scholes, stock legs at spot; max profit/loss,
    None = unbounded or not defined by the earliest expiry, e.g. a reverse
    calendar; breakevens; lognormal probability of profit; `curve` of
    `[price, $]` points per unit for the dashboard's payoff diagram) and `warnings`
    (non-live or missing quotes, markets wider than 25% of mid, model-only
    greeks, front expiry < 7 days, too few shares for a stock-holder
    strategy). Stock-holder strategies include the held shares (one
    contract's worth per unit) in greeks and risk, and report `shares_held`;
    the order never buys them. `max_risk` ($) sizes the quantity as the
    units whose max loss fits it (400 if not even one, or if undefined)
  - Orders (`POST /options/strategy`, `POST /options/order`): one leg → plain
    option limit for ratio × quantity contracts; 2-4 legs → one IB BAG combo
    `BUY` whose limit is the signed net premium. Prices snap to the
    contract's IB market rule (fallback $0.05/$0.10, for that order only when IB
    doesn't send the rule within ib_async's fixed 1 s: never cached), rounded toward
    marketable. Explicit legs also close or roll existing positions. The
    unlimited-risk gate (`_uncovered_after`, `option_math.uncovered_calls`)
    is structural and runs on the account's position *after* the order
    (existing options and shares on the underlying included, no quotes
    needed): short calls must be covered by long calls expiring no earlier
    or by shares, so closes, rolls and covered calls pass while naked calls
    and reverse calendars are a 400 unless `allow_undefined_risk` (an
    account already uncovered is only blocked from selling more calls). A
    limit with the wrong sign for the position is a 400. A symbol whose
    regime can't be read is retried at most every 5 min (quotes fall back to
    a 35% IV estimate meanwhile)
  - Positions: `GET /options/positions`; `POST
    /options/positions/close/{conId}` (cancels resting orders as a stock close does; a 400 while a
    working combo order includes the leg, which a leg close would over-close alongside it;
    limit at the touch or mid). `/positions/close-all` still closes stock
    only, and a combo is closed leg by leg here — or in one order by sending
    the reversed legs to `POST /options/order`. Equity options only (no index
    options such as SPX); orders outside RTH queue for the open. `/positions/` rows carry `conId`/`localSymbol` (+ expiry/strike/
    right/multiplier for options); open orders and executions carry
    `secType`/`localSymbol` (`comboLegs` for combos; `expiry`/`strike`/
    `right` for options). `BackendClient` filters
    positions, open orders and executions to `secType == "STK"`, so algos
    never see option rows on their symbols
- Market scanners: `GET /watchlist/top-trade-rate` and `/watchlist/most-active`
  (the algos' universes), and any of IB's 242 stock scans with
  `GET /watchlist/scan/{scan_code}` (e.g. `HIGH_OPEN_GAP`, `LOW_OPEN_GAP`,
  `SCAN_stVolumeVsAvg5min_DESC`, `HOT_BY_VOLUME`,
  `TOP_STOCK_BUY_IMBALANCE_ADV_RATIO`, `HALTED`; codes are case-sensitive;
  `GET /watchlist/scan-codes` lists them, cached a day): `limit` ≤ 50,
  `location` STK.US / STK.US.MAJOR (default) / STK.US.MINOR, `price_above`,
  `avg_volume_above`, `market_cap_above_m` ($ millions) and any other IB
  filter tag as repeated `filter=NAME=VALUE` (`stkTypes=inc:CORP` drops ETFs,
  `changePercAbove=3`, `shortSaleRestrictionIs=false` ...). Rows are ranked
  symbols only (a scan IB refuses is a 503 with its reason, never an empty list): IB sends no values (no gap %, no relative volume), and keeps
  no scanner history, so a scanner-picked universe is backtestable only from
  recordings. Trading-time scans (TOP_TRADE_RATE) return nothing outside
  their session; gap scans show the last session's gaps until the open
- News (a headline request TWS doesn't answer is asked for one more next time and the answer cut: TWS
  left those lost in an outage hanging for hours, `news_service`; the subscribed providers are asked once in 10 min, not
  with every headline request; headline requests are asked one at a time, 0.2 s apart and not within 1 s of a new
  order, so news never queues ahead of an order): providers (`GET /news/providers`), headlines (`GET /news/headlines/{symbol}`,
  newest first, `time` in UTC with its offset — IB stamps them in UTC —
  optional `provider_codes` / `total_results` (≤ 300), and `start` =
  `YYYY-MM-DD HH:MM:SS.0` UTC, an exclusive "before" cursor for paging back;
  IB ignores `end`; Dow Jones goes back ~6 months, Briefing.com sparsely to
  late 2023), and article
  bodies (`GET /news/article/{provider_code}/{article_id}`); needs IBKR
  news-feed subscriptions. Sentiment scoring lives in the algos
- News card (dashboard): `/news/feed` rows (the first 20, the rest on a button) with kind, importance and FinBERT tone (SEC filings have none), beside what the news algo's drift rule did
  (`GET /news/decisions`, read from `algo/logs/news_sentiment.decisions.jsonl`, one line a story)
- News feed (`GET /news/feed`, `core/company/news_feed.py`, `services/company/news_feed_service.py`): one stream of new news from
  every source, in the order it reached the backend, retellings marked (`same_as`), FinBERT scored, tagged with a
  `kind` and `importance` (`core/company/news_kinds.py`: earnings / guidance high, management change / share sale medium,
  else low; how far such news usually moves a stock, not which way); recorded in
  `backtest/data/news_feed/<day>.jsonl` (compares who had a story first). IB headlines join from the reads made anyway
  (no extra request; stamped within 10 min); SEC 8-K / 6-K / 13D are polled every 30 s (`agents/sec.py`; needs
  `SEC_USER_AGENT`, `NEWS_FEED_SEC=0` = off). The last two days' files are reloaded at a restart; `?symbols=` keeps
  those stocks' IB headlines collected (every 60 s, for 10 min after the last ask); a source failing 5 min is in
  `/health` `news_feed.down` (Discord alert, preflight warns). No algo trades on it yet
- Share sales (`GET /news/share-sales/{symbol}?since=`, `services/company/share_sales_service.py`): the company's SEC filings since then
  by which it sells shares or registers them (424B1/4/5/7, S-1, S-3, F-1, F-3, an 8-K item 3.02), asked of the SEC per company, so a
  restart misses none; not in the news feed. `BackendClient.share_sales`, None = unknown. The simulator reads `share_sales.json` in the data folder
- News analysis (`POST /news/tone`, `POST /news/second-look`, `services/company/news_analysis_service.py`; algos:
  `BackendClient.news_tones` / `news_second_look`), one for every algo: FinBERT (`app/core/company/finbert.py`, optional
  `requirements-news.txt`, loaded once on first use, scored in a thread; without it a 503) and Claude's buy / skip
  (through `agents/llm.py`, imported only when asked; asked on a paper account only, whoever asks; capped at
  `NEWS_CLAUDE_USD`, $0.25 a day for all algos, apart from the agents'; a refusal, the cap or no access = skip).
  The simulator serves the tone and answers every second look with a skip
- Algo control: `GET /algos/` lists every algo with its lifecycle stage (`stage`: idea / backtest / paper /
  running / retired / tool, and a one-line `verdict`, kept in
  `algo_service.ALGOS` in step with the research register; the card shows a
  badge and Start warns for retired or untested algos), whether it's running (pid
  marker `backend/algo/logs/<key>.pid`, written with the run log only by the algo's own run, its script as
  `__main__`: a process that imports an algo module and logs prints to its console only), its active sessions, `owned` symbols (cut to what
  the account still holds on the same side, from the IB session's positions:
  a ledger only shrinks when its algo reads positions, which a stopped or idle
  one doesn't; for a running algo only entries older than the 60 s
  fresh-fill window are cut; dropped symbols in `owned_stale`, the
  ledger file untouched; uncut while IB is disconnected)
  and a summary of its latest run log (events classified as order / fill /
  exit / risk / skip / error / info, logged realized P&L); the data
  recorders (`trades: False`) also carry `recording` (`last_write`, `age_s`,
  `expected`, `stale`: quiet longer than `records.stale_seconds` in a session
  it should record, from the newest file in its latest
  `backtest/data/<dir>/<date>/` folder);
  `run_env_stale` for a running algo: the pinned `run_env` variables the
  registry has changed since this backend started that process, as
  `{name: {running, current}}` (`{}` = up to date, null = unknown: not running
  or started elsewhere; the launch is saved in `logs/<key>.run_env.json`).
  An algo reads its env once, so e.g. a new `PAPER_SYMBOLS` split reaches
  top trade rate's `TTR_EXCLUDE` only after a restart; the card shows
  "restart to apply" and `./start.sh deploy` prints those algos.
  `code_stale` for a running algo (any starter): the project files its script imports,
  directly or through other project files (`app/core/code_age.py` reads the `import`
  statements, runs nothing), modified after its process started (`ps` start time), repo-relative
  (`[]` = up to date, null = not running). A process keeps the code it imported, so a deploy reaches
  it only after a restart; the same badge and deploy line show it.
  `protection` per owned symbol: the shares the algo's own (`algo:<key>`)
  working exit-side stops / trails cover, from the IB session's open trades
  (no request), with `status` ok / over (more than held: two live stops
  would over-sell into the other side) / under / none / pending (no stop on a fill
  inside the 60 s fresh-fill window that the account doesn't hold: just opened or just
  closed, not alerted on), and `expected` false
  for the algos without broker stops by design (`NO_BROKER_STOPS`: dm, rsi, month-end,
  pairs, options); null while IB is disconnected. The card shows a red
  line for over, and for under / none where a stop is expected.
  `GET /algos/{key}/log` tails that log. `POST /algos/{key}/start` (optional
  `{"sessions": [...]}` for algos with configurable sessions) launches it as a
  detached process with the algo's pinned `run_env` from `ALGOS` set (ORB: the
  forward test's nine `ORB_SYMBOLS`, shown on its card) (console output in `logs/<key>.console.log`; 400 if already
  running or if it exits immediately); `POST /algos/{key}/stop` sends SIGINT
  (stop, positions keep their broker stops) or, with `?flatten=true`, SIGUSR1
  (the algo closes only its own positions, then exits)
- Agents (`GET /agents/decisions?day=`, `services/algos/agent_service.py`): a row per piece of news the agents read (first look +
  study) and per review of a position: decision, forecast, reason, order or refusal, cost, how the forecast ended; read from
  their journal files (`backtest/data/agent_desk`), never by importing `agents` (its SDK isn't in the Docker image)
- Backtests (`/backtests/*`, `services/algos/backtest_service.py`; no IB needed):
  `GET /backtests/` lists the result folders (`backend/backtest/results/`,
  made here or on the command line; research folders there without a run's
  meta / summary / sweep file and not named `<algo>_run|sweep_<ts>` are left out) with status running / done / failed /
  stopped, the algos that can be backtested and what the bar data covers
  (symbols, days, `extended_hours`: a file starting before 09:30);
  `GET /backtests/{id}` returns a run's summary + round trips or a sweep's
  ranked rows, plus the console tail; `GET /backtests/bars/{symbol}?start=&end=`
  serves the data folder's 1-minute bars (merged above 1500 bars);
  `POST /backtests/run` (`algo`, `kind` run | sweep, `start` / `end`,
  `overrides` = `NAME=value` items, `grid` = `NAME=v1,v2` items) launches the
  CLI as a detached process group writing `meta.json` + `console.log` into
  its folder (one at a time; 400 if it exits at once, e.g. no bars);
  `POST /backtests/{id}/stop`, `DELETE /backtests/{id}`
  Versions (`app/core/algo_versions.py`): the first trading day each set of an algo's trading rules ran. The
  scorecard judges and sums the current version only (`version*` fields; `all_*` = every version). A change to
  entry, exit, size or stock choice adds a line there (and re-sets the expectation)
  `GET /backtests/scorecard?day=` is the paper scorecard (`backtest.performance.scorecard`)
  read from the fills already saved in `backtest/data/executions` (no IB
  request; `day` = a saved day, default the latest, 404 otherwise; option trades count too, a spread as one,
  paired by contract, combo summary rows skipped): per algo
  the day's and all closed trades with net / fees, open lots, the
  expectation and its checks (OK / OUTSIDE / WAIT); the net-per-trade check judges each trade
  re-priced at IBKR Fixed (`pnl_fixed`: the expectations were written under Fixed; the paper
  account still bills Fixed, every saved day 11-24..12-02, so the two agree), the line also shows what IB charged
  and the net at Tiered (`all_net_tiered`, each order re-priced from its fills' liquidity: what the
  trades net on the live account's Tiered plan, whatever paper bills); `account` = the day as TWS shows it (base
  currency, every trade and the open positions' move) and its parts in USD, as of the day's last save before its
  after-hours session ended (`later` = fills since)

**Frontend (single-page trading desk, see `frontend/README.md`):**
- Top bar: mode, TWS / IB-server / live-data status (red banner naming what a
  competing IBKR login blocks; another while `/health` `portfolio` misses held positions for
  10 s+), an "IB requests" dot from `ib_runtime` (amber on
  throttling or any timed-out / refused / failed request; counts in its tooltip), session clock, cancel-all and flatten-all
  kill switches
- KPI strip: net liq, P&L, leverage, open risk to stops, margin cushion
  (account values in the base currency, ratios converted via `ExchangeRate`)
- Scanner watchlist (scan picker: top trade rate, stocks in play, hot by
  volume, gap up / down, halted; the Scan Recorder's filters) + chart + order ticket (live quote with DELAYED/FROZEN
  tag, spread gate, bracket orders with risk-based sizing, one-click
  protective stop); dashboard orders are tagged `manual:dashboard`
- Order book card (`OrderBookCard.jsx`, below the Protect card): Level 2 of the books the
  backend already streams (the Book Recorder's, and top trade rate's when it runs the book rule; IBKR allows
  3), read with `peek` so it never takes a line: a tab per book (clicking one also selects that
  symbol for the chart, ticket and options panel), a 10-level
  ladder with exchange and size bars, spread / mid / microprice, the imbalance gauge with the order-book
  rule's entry thresholds (0.6 / 0.45) and who reads the book; polls only while open
- Options panel for the selected symbol (`OptionsPanel.jsx`): regime read-out
  and suggested strategy; strategy builder (`Auto` or a catalog strategy,
  contracts or max-loss sizing, DTE) and a chain view for picking up to 4
  custom legs (also closes / rolls); both call the backend previews and show
  legs, max profit / loss, breakevens, chance of profit, greeks, warnings and
  a payoff diagram (`PayoffChart.jsx`, drawn from `risk.curve`). Orders
  always confirm and send exactly the previewed legs to `POST
  /options/order`. A Positions tab lists option positions with Close. The
  regime query is debounced per symbol (it costs IB history requests)
- Protect card (`ProtectCard.jsx`), shown only while a manual stock position
  has nothing protecting it (no stop / trail for all its shares, no long put
  or call on it, no market hedge; algo positions excluded): for the
  uncovered shares, a 2 x ATR stop (recommended), options for 100+ shares
  (protective put or collar on a long, protective call on a short; one
  contract per 100 shares, the remainder flagged for a stop; priced by the
  options preview) and a market hedge in
  VOO / IYW (flagged weak when it removes < 30% of the variance; an ETF
  held the other way as another position's hedge is skipped, since IB nets
  shares), each
  recomputed at the live price and placed only after a confirmation. A
  manual VOO / IYW position of at least 80% of a position's suggested hedge
  counts as its hedge (`insights.betaCover`); the table shows "β-hedged" and
  "Hedge leg"
- Positions (stock only: `insights.holdings` excludes option rows, which
  share the underlying's symbol) with protection status (stops, long
  options, market hedges: `insights.withHedges`; an algo position held
  without a broker stop by design, from `/algos/` `protection.expected`, shows
  "No stop (by design)" and doesn't count as unprotected) and owning algo
  (from the ledgers), exposure chart, working orders and fills with their
  source (`orderRef`) and, for options, strike / right / expiry or combo legs
- Algo cards: status, sessions, run stats, live log tail; Start (with session
  checkboxes for top trade rate), Stop, Stop & flatten; a flask button opens
  the new-backtest form for that algo; the recorders are a separate "Data
  recorders" list (last write, amber when `recording.stale`)
- Allocator card (`AllocatorCard.jsx`): each algo's size today, its parts (also of a switched-off one), both switches and every
  setting; on a live account saving asks first
- Agent decisions card (`AgentCard.jsx`, below the algo cards, hidden until an agent has decided something): a day's
  decisions with reasons, orders and cost; Studied / Trades / All (with the routine ones)
- Performance calendar card (`CalendarCard.jsx`, above the scorecard): a month of days with the net result of the trades
  closed that day (`GET /backtests/calendar`, `scorecard.calendar`: the scorecard's totals for every saved day), week and
  month totals; pointing at a day floats its algos (trades, fees, net) over the calendar, a click shows them below with TWS's figure.
  Today is added live (`backtest_service.today`: the IB session's fills and positions, saved nowhere; read every 20 s); its figure is TWS's own for the day (open positions' move, test and manual fills in; the last one IB gave while a fill is under a minute old): per algo the
  trades closed so far and, apart, `open` / `open_net` = what it still holds, gain since entry at the account's price before closing fees
- Paper scorecard card (`ScorecardCard.jsx`, below the algo cards): every
  algo's real paper trades after commissions per saved day and so far, net
  per trade vs its expectation and the check badges (and per algo the e2e
  test fills left out and lots dropped after an early save); a day picker; how TWS's figure for
  the day fits the total; today appears once `python -m backtest scorecard` saved it after the close
- Backtests panel (`BacktestPanel.jsx`, charts in `BacktestCharts.jsx`): run
  list, New backtest / sweep form, and per run the headline stats, equity
  curve by trade, daily P&L bars, P&L by symbol / exit type / side, the
  trades table and the selected trade drawn on its real bars; sweeps are a
  sortable ranked table

## Backtesting (`backend/backtest/`)

By purpose: `sim/` (the simulated backend and the runner), `recordings/` (reading what the recorders saved),
`sources/` (data from outside: IB bars and news, SEC, FINRA, futures), `daily/` (strategies on daily closes),
`performance/` (scorecard, reconcile, exits, execution quality); `bars`, `book`, `columnar`, `datasets`,
`offsite`, `redact` and `__main__` at the top. The commands (`python -m backtest ...`) are the same.

Runs the unmodified algo modules against a simulated backend on simulated
time (about a second per trading day). `SimHTTP` replaces
`BackendClient.http`, so the whole client and algo code path is exercised.

- Time: every clock read goes through `app/core/clock.py` (`now_ny`, the
  ledger's settle window, cooldown / cache timers). `backtest/sim/vclock.py` is an
  asyncio loop whose clock jumps to the next timer and points `clock` at it.
  New algo code must use `now_ny()` / `clock.monotonic()` / `asyncio.sleep`,
  never `time.time()`, `time.monotonic()` or `datetime.now()`. Nothing may await real I/O there (time would
  run away): `clock.simulated()` tells, and `agents/llm.py` then makes its model call block instead.
- Data: real 1-minute bars in `backtest/data/` (`fetch` pages back through
  `GET /market/history?end=`; `fetch --scanner` also saves the day's scanner
  list, which becomes that day's universe). Data files are Parquet (`backtest/columnar.py`, docs/data.md):
  read one with `columnar.dict_rows("<dir>/<name>.csv")` and list a folder with `columnar.names`, never
  `open` / `glob("*.csv")`; Parquet only (a CSV raises `UnconvertedCSV`) except the recordings
  (`recording=True`, or a folder `datasets.py` catalogues as a recording: the open day's CSV); `python -m backtest data --parquet` (nightly in tick_close.sh)
  converts the finished CSVs. Per-second quotes and the Level 2
  book inside each bar are modelled (`sim/synth.py`); `sim.edge` is the assumed
  correlation between book imbalance and the coming move — results for
  book-driven entries are only as good as that assumption, so sweep it.
- Real spreads: minutes in `1min_bidask/` (`fetch --quotes`) use IB's average
  quoted spread; the model covers the rest and is 2-10x off in many windows.
- Split-adjusted history: IB's bars are adjusted for later splits (SOXS reads
  at 200x its 2025 price), which breaks whole-share sizing. `splits.json` in a
  data folder (written by `python -m backtest splits --write`) puts a symbol back on its traded scale on read (`bars.py`; the
  CSVs keep IB's prices); run summaries show gross vs fees in bp and warn when
  the median trade is under 5 shares.
- Broker (`sim/broker.py`): limits take the book then rest; stops / trails /
  IB adjustable stops; bracket children; OCA cancel / reduce; on-close orders (MOC / LOC: the whole order at the
  day's official close from its daily bar, else the session's last price, no spread; an LOC the price doesn't reach is cancelled; refused after 15:50,
  close-shifted); RTH gating; `/health` served flat like the
  real one, `mode` = `sim.mode` (default `paper_trading`: live-only rules such as ttr's loss limit off);
  DAY expiry; IBKR Pro commissions; lagging `/positions/` prices; with
  `sim.ssr=1` SEC Rule 201 (a short under the restriction rests a tick above the bid).
- Results record their `settings` (`runner.settings`: every `sim.*` value as it ran, the plan
  billed vs the algo's, real-quote coverage, books / scans source) in `summary.json` / `sweep.json`.
- `sim/runner.py`: one window per trading day in parallel worker processes
  (continuous for the multi-day algos); `--jobs` (default one per CPU) is only the most at
  once: `backtest/sim/workers.py` starts 2, measures each finished worker's peak memory and adds
  workers while free memory minus a 4 GB reserve (`BACKTEST_MEM_RESERVE_GB`) fits another
  (x1.3), none new below 25% free (12-02 08:02: 13 workers of 3-5 GB froze the Mac); overrides are algo constants
  (`NAME=`), simulation parameters (`sim.NAME=`) or import-time env vars
  (`env.NAME=`; `env.IB_PRICING` = the plan the algo's cost logic assumes, `sim.fee_plan` = the
  simulated bill). The algo's ledger / journal files go to a temp folder per
  run, never `backend/algo/logs/`.
- `/market/history` durations in seconds count trading time, as IB's do
  ("3600 S" just after the open reaches into the previous session).
- Measuring `sim.edge`: `algo/tools/book_recorder.py` (dashboard card "Book
  Recorder", registered with `trades: False`; places no orders) saves the live
  book of the top-trade-rate names once a second to
  `backtest/data/book/<date>/<SYMBOL>.csv` (`backtest/book.py`), rotating 3
  symbols every 5 minutes and tracking each one's quote for 3 minutes after
  its turn; every scanner name it sees is added to
  `backtest/data/scanner/<date>.json`, that day's backtest universe. From 07:00 to 09:28 it records
  3 books at a time into `book_pre/` (`REC_PRE_FROM`, empty = off; names from HOT_BY_VOLUME when IB leaves the
  top-trade-rate list empty). In the session it needs the 3 depth lines: stop the order-book algos or split
  the lines (`TTR_DEPTH_LINES` / `REC_DEPTH_LINES`). `python -m backtest edge`
  (`backtest/performance/edge.py`) reports the imbalance-to-next-move correlation with an
  interval, what followed the entry signal, and the `sim.edge` that
  correlation corresponds to (same measurement on the simulator's book).
  `python -m backtest calibrate` (`backtest/sim/calibrate.py`) compares the
  simulator's book with the recorded ones at the same seconds (imbalance
  spread, standing lean, persistence, signals per hour, quote moves); the
  book model's `sim.imb_*` defaults and the quote that holds still between
  trade-throughs (`sim.quote_hold`, for multi-tick names) come from it. Depth is not fitted: the depth feed shows
  only part of the market.
- Spreads outside RTH: `algo/tools/quote_recorder.py` (dashboard card "Quote
  Recorder", `trades: False`) saves `/market/quote` every 5 s for
  `QREC_SYMBOLS` (SOXL SOXS SPY QQQ TSLA NVDA) in every session to
  `backtest/data/quotes/<date>/<SYMBOL>.csv` (`backtest/recordings/quotes.py`).
  `python -m backtest spreads` puts the recorded median / p90 spread next to
  the simulator's per window (overnight, pre 04-07, pre 07-09:30, regular,
  after 16-20, and `closed` = no session trades: weekends (IB's 24/7 session quotes them
  from Fri 2026-12-18 20:00), holidays, by the market calendar, so they stay out of the clock
  windows; `--same-days` once the recorded days' bars are fetched). The
  spread model was fitted on RTH books only; IB has no overnight 1-minute
  bars, so the overnight window has a recorded side only. Rows carry the
  touch's sizes (`bid_size` / `ask_size`; a file started without them keeps
  its columns). Follow mode (`QREC_FOLLOW`, default `top_trade_rate`; empty =
  off): every `QREC_FOLLOW_SECONDS` (1) the quote of each symbol a followed
  algo's ledger holds (read only, re-read every 5 s; at most `QREC_FOLLOW_MAX`,
  8, newest fills first: each holds a quote line) goes to
  `backtest/data/quotes_held/<date>/<SYMBOL>.csv`: the touch during a hold, for
  exit research (ttr stops reading a symbol's book once it enters: 2 of 236 real
  trades 11-25..12-04 had a recorded book for most of the hold).
- Scanner universes: IB keeps no scanner history, so
  `algo/tools/scan_recorder.py` (dashboard card "Scan Recorder", `trades:
  False`) snapshots `backtest.recordings.scans.JOBS` on trading days through
  `/watchlist/scan` (price > $5, avg volume > 1M, market cap > $1B):
  HIGH/LOW_OPEN_GAP 09:31-10:31 every 15 min, SCAN_stVolumeVsAvg5min_DESC
  (common stock only) and HOT_BY_VOLUME 09:30-11:30 every 5 min, buy/sell
  closing imbalance 15:45-16:00 every minute (moves with an early close), the same two scans 09:00-09:29 every
  minute for the opening auction (common stock only, saved as `<CODE>_OPEN`), TOP_TRADE_RATE / HOT_BY_VOLUME every
  minute and TOP_PERC_GAIN every 5 from 07:00 to 09:29 (`<CODE>_PRE`; their names stay out of the nightly bars),
  HALTED every 5 min, TOP_PERC_LOSE / TOP_PERC_GAIN at 15:45 / 15:50 / 15:55 and HIGH_OPT_IMP_VOLAT_OVER_HIST /
  HOT_BY_OPT_VOLUME once at 15:30 (both close-shifted, from 2026-12-14), TOP_TRADE_RATE every
  minute (as the algo asks it, no filters, but 50 rows: the algo reads the top 20, and IB's
  first 20 of 50 equal its 20-row answer, so the simulator's cut to the asked limit replays the
  algo unchanged), into `backtest/data/scans/<date>/<CODE>.csv` (ts, ny,
  slot, rank, symbol; rank -1 = scanned, nothing matched). Each slot is
  recorded once and never backfilled. `scans.read` / `scans.symbols_on` give
  the snapshots and every name seen. `fetch --scans DAY,...` pulls 1-minute
  bars (5 trading days ending that day; `--daily` once per name) for each
  day's recorded names, and the simulator serves the recordings as
  `/watchlist/scan/{code}` (`scans.SimScans`, `--scans-dir`): the day's latest
  snapshot whose recording time is at or before sim now, as recorded whatever
  filters are asked; a 404 before the day's first snapshot or on an
  unrecorded day/scan, so a gap in the recordings never reads as a quiet day. The
  simulated `/watchlist/top-trade-rate` serves the TOP_TRADE_RATE recording too
  (empty after 2.5 min without a list; a fixed stand-in with a warning on
  unrecorded days: don't quote those as top trade rate's results).
- Supported: top trade rate, ORB, VWAP breakout, gap continuation, order
  flow imbalance, SOXL/SOXS, pairs, dual momentum, RSI pullback, news
  sentiment (continuous run; `/news/headlines` is served from the headline
  archive, `backtest/sources/news.py` / `--news-dir`, each headline `sim.news_delay`
  = 60 s after its whole-minute stamp; `fetch --news` builds the archive by
  paging each symbol back and merging by `articleId`). Not option regime.
- Daily strategies (`backtest/daily/engine.py`, `python -m backtest daily`): target
  weights on daily closes over years, against SPY and 60/40 baselines, with a
  tune/judge `--split`; the strategy sees closes up to today only. Use
  adjusted daily bars (`fetch --daily ... --adjusted`). Screens ideas before
  they're built as algos; it doesn't model intraday fills. `fetch --index`
  adds CBOE index closes (VIX 2006+, VIX3M 2009-08+, VIX9D 2018+) for
  strategies to read lagged one session (they print at 16:15): built-ins
  `vix_term` and `vol_managed`.
  `--universe` (`backtest/sources/universe.py`) gives it point-in-time index
  membership (the S&P 500 history CSV, see the README): `ctx.members` and
  the `ew:members` baseline. It warns of members whose bars are another company's (a reused ticker: under
  $3M a day while in the index; `--drop-suspect` leaves them out). Delisted members have no IB bars, so it prints
  the share of the index it could price. `--factors` regresses each strategy's daily excess
  return on the Fama-French 5 factors + momentum (`backtest/daily/factors.py`, `backtest/data/ff_factors`):
  alpha / year with a Newey-West t, betas, R^2, over the days the factor file covers (it ends a few
  weeks back: the share is printed).

## Trading Algos (`backend/algo/`)

Standalone algos run as separate processes but do **not** open their own IBKR
connection. They drive the always-running FastAPI backend over HTTP (default
`http://localhost:8000`, override with `BACKEND_URL`), so the backend keeps
the IB session, the market-data subscriptions and the risk state in one place.

Backend positions are each algo's source of truth for what is held, but an
algo only *manages* what it opened: every algo order is tagged `algo:<key>`
(IB `orderRef`, via the `X-Order-Ref` header that `BackendClient(owner=...)`
sends on each request), and each algo keeps an ownership ledger
(`backend/algo/logs/<key>.owned.json`, `utils.ledger.OwnershipLedger`) of its
own fills, shrunk to the broker's holdings on every positions read (never
grown by manual shares; fresh fills protected for 60 s; a failed read never
wipes it; `cap` after one of its own stops sold part of a position, idempotent; a broker stop that fills
between polls isn't recorded, so on a symbol another owner also holds it shows only once the account drops below the
ledger). Restart adoption uses `owned_positions_answered()` (asked again until the backend answers: it
runs once, and a failed read taken for flat left positions unmanaged for the whole run) and SOXL/SOXS's
holding check `owned_positions()`, so a position placed by hand — e.g. from the Claude app
— never gets an algo's stops, profit-taking or end-of-day flatten.

Only real trading algos live in `backend/algo/`; the programs that never trade
(the recorders, the Discord notifier) live in `backend/algo/tools/`, and what both
share in the `backend/algo/utils/` package, whose
`__init__` re-exports the common names (`from utils import BackendClient,
run_algo, ...`; patch a name in its defining module, e.g.
`utils.ledger.OWNED_SETTLE_SECONDS`). Algos import `clock` from `utils` too,
never `app.*` directly: `utils` puts `backend/` on the path. Shared mechanics: `BackendClient` (`utils/client.py`, the async HTTP
wrapper for the backend REST API; idle connections expire after 3 s, before
uvicorn's 5 s keep-alive, and a GET that loses its connection is resent once; a POST waits 45 s
(above the backend's slowest order: a 15 s contract lookup + the 20 s fill wait) and carries an
`X-Request-Id`: one that never connected is sent again, one whose answer was lost is resent marked
`X-Request-Retry`, and the backend (`app/core/idempotency.py`) answers it from the first request,
waiting for it if it still runs, or with a 409 when it doesn't know the id (a restart in between),
so an order is never placed twice and a slow fill isn't reported as a failure; a GET path that keeps failing is logged on its first failure, then once per 15 min
with the count, then once when it answers again, each failure in one line with the HTTP status and the backend's `detail`; a close answered 404 (the account holds none: a broker stop filled first) is logged as "already flat?", not as a failure, and `close_outcome(symbol)` words the caller's line the same way (`close_found_flat(symbol)` tells it apart: top trade rate's flip / time close then re-reads positions and puts its stop back only for the shares still held, none if flat, since a full-size stop on a flat account would open the reverse position) (httpx's own text adds a second line, a link that error alerts then quoted) — market data, positions, orders incl.
`fill_limit` (marketable limit that cancels and re-reads the remainder) and
`buy_with_stop`, cancels, closes, open orders (`open_orders()` is None, never `[]`, when the
backend couldn't be asked: a restart that read a failed read as "no stop working" placed a second stop;
the restart reconciles of ttr / gap / ORB use `open_orders_answered()`, asked again for ~1 min, then
the algo stops with an error rather than guess), `market_data_live()`, and the option calls
— regime, chain, strategy / legs preview, combo order, option positions —
which return `(data, error)` so refusals can be reported), `OwnershipLedger`,
`run_algo` (every algo's `main()`: SIGINT/SIGTERM stop; both, and a flatten, first let order work in progress
finish, at most 25 s, so a fill is booked and a stop being replaced is placed: decorate a new method that sends,
waits and records, or cancels a stop before placing / closing, with `utils.order_work`; a second SIGINT / SIGTERM
stops at once; SIGUSR1 cancels the
run loop and calls the algo's `flatten_owned()`, again every 10 s while its own positions are still held,
up to 2 min, then logs `flatten error: still holding ...` if not flat and puts a protective stop back on
what is still held through the algo's `restore_stops` (ORB, gap, VWAP, top trade rate, order flow, SOXL/SOXS (a GTC
stop-limit worked 04:00-20:00, at the disaster stop's level or the software stop's), news (the software stop's
level: -3%, or the trail's floor once $3 is locked): `BackendClient.protect` counts the shares its own stops / trails
still working have left to fill (a part-filled stop covers only its remainder) and places a stop for the rest, never
more; nothing on unreadable positions or open orders), naming what has none), `make_logger` (console +
per-run file logs; `[MM-DD HH:MM:SS]` stamps for the algos running past midnight or deciding once a day: soxl,
news, dual momentum, pairs, RSI, options, so `scripts/pnl_check.py` dates each line without guessing), `breakeven_stop` / `half_spread` (`app/core/orders/costs.py`:
a break-even stop is where a stop-out nets >= 0 after both IBKR Pro
commissions, the exit's half-spread and 2 bp slippage — never the raw entry;
the backend's hedge commissions use the same `commission`),
`fills.realized_today` (today's after-fee P&L from the
fills, for daily loss limits), the `ema`/`rsi` indicator math, and the clock/session
helpers (`now_ny`, `session`, `session_end`, `close_shifted`). Strategy logic,
session gating, and position management stay in each algo file.

All algos price marketable limits off the live bid/ask (`/market/quote`), skip
entries when the spread is too wide to pay for, pause entries (and software
stops) while market data isn't live, and follow a cancel-then-place
convention for protective stops (never two live SELL stops on one position; ttr and ORB replace a
stop only after `BackendClient.cancel_confirmed` says IB ended the old one unfilled: the backend answers
a cancel when it sends it, and a stop that filled meanwhile, or is still cancelling, keeps its id and is
looked at again on the next pass; VWAP, news and order flow confirm the cancel the same way before an exit sell, which
is sized from their own count, so a stop or trail that filled while cancelling never leads to a second sell: what it
sold is the stop / trail order's own fill count (as order flow reads it), never the account's position, which on a
symbol others also hold would count their shares; the ledger is capped at the rest (`BackendClient.cap_owned`) and the
rest re-protected; news manages its positions from `owned_positions()`, as VWAP does).
A failed positions read is None, never flat: the cycle is skipped (stops at the broker keep working). On a
restart every algo keeps the stop / trail it already has working (`BackendClient.adopt_exit_order` for ORB, VWAP,
news and order flow; news and order flow then cancel it before selling), never a second one beside it.
An algo closes only its own shares: `close_symbol(symbol, shares)` (ORB, gap, top trade rate; the backend then leaves
other owners' shares and orders alone), after `BackendClient.exited` has asked whether one of its exit orders,
completely filled, already closed them all; its ledger drops the symbol once that close has filled, so what the account
still holds is never adopted, and a start takes over (SOXL/SOXS: cancels) only orders with the algo's own tag; order flow
sells no more than the account still holds of its shares (a flatten-all sold them: booked, not sold again). An entry's fill
is read once IB has ended the cancel of its remainder (`_cancel_remainder`).
Backstop for a broker stop that doesn't fire (IB held RUBI's for a share locate, 2026-12-22): top trade rate, ORB, gap
and VWAP close at once when the price and the live quote are 0.5% past the stop for 20 s (`BackendClient.stop_failed`; order flow and
SOXL/SOXS have software stops anyway).
Close-anchored times (flatten, late entry cutoffs) follow the real close via
`close_shifted`. The RTH entry algos (ORB, VWAP, gap continuation, top trade rate, order flow)
enter through `BackendClient.enter_with_stop` (`buy_with_stop` for longs): an IB bracket so the protective
stop is live the instant the entry fills; the stop is priced off the limit
(worst-case fill), resized on partial fills, and replaced if IB rejected it.

- `top_trade_rate_algo.py` — paper runs `TTR_RULE=pullback` since 2026-12-31 (`utils/pullback.py`, pinned in
  `run_env`, at the user's request, not backtested): from the scanner's names, common shares / ADRs at $5+,
  $20M a day, spread <= 0.2%, company score (`utils/company_score.py`: sales growth, profit and cash flow over
  assets, dilution, ranked against every company in the SEC file, so run `backtest fundamentals`; no file = no
  buying) in the better half; buys a pullback to VWAP that breaks the last three 5-min highs (above the open
  and VWAP, RVOL >= 2), stop one 14-day range under, which IB turns into a trail one range behind from one
  range up; $1,500, 4 a day, 3 at once, stop buying after -$300, out 15:55, buys only, regular session. No
  Level 2; the scanner ranking and its logs still run. The book rule (the script's default, `TTR_RULE=book`):
  enters on the order book alone. The
  TOP_TRADE_RATE scanner names the active stocks; IB allows only 3 concurrent
  depth requests, so 3 are watched at a time (`TTR_DEPTH_LINES`). Which ones:
  the algo scores every eligible name each scan (`rank_score`) from its quote
  (sampled every 10 s) and 1-minute bars — spread, range vs spread, a fast
  move either way (5-bar and 60-s mid move vs its volatility), a volume surge
  against its own normal, recent dollar volume and scanner rank — and only the
  best-ranked eligible names of each minute's scan get the depth lines: a watch lasts
  while its name stays at the top (its reads carry over) and ends at the first scan it
  doesn't (off the scanner, outranked, entered, in a cooldown); each watch's start and
  end, with the reason, and each entry signal go to `logs/top_trade_rate_turns.csv`; the top 6 (`TTR_RANK_TOP`)
  are logged per scan;
  scores go to `logs/top_trade_rate_rank.csv` (`time` UTC, `ny` New York like the turns file and journal;
  `watched` = among the logged top, `depth` = given one of the algo's depth lines that scan). A second score for the same names (`shadow_rank`: spread first, a
  20-day rise less today's run-up, shrinking sales cost points) is only logged, `logs/top_trade_rate_shadow.csv`, to compare both on later
  days (`TTR_SHADOW_RANK=0` = off). `TTR_RANK=0` is the old
  rotation. Each is read every second for its depth-weighted imbalance
  (`utils.indicators.book_imbalance`: (B−A)/(B+A) with level i weighted 0.6^i, same
  price merged across exchanges). A 5-read mean ≥ 0.6 with the latest ≥ 0.45
  (`TTR_ENTER_IMBALANCE`, `TTR_ENTER_LAST_MIN`) enters at once: buys on bid
  pressure. Ask pressure does nothing since 2026-12-28 (`TTR_SHORTS=1` sells it short, RTH only: its 386 real
  shorts to 12-24 lost $1.79 each at Tiered, its 387 buys $0.67). No trend, momentum, RVOL,
  tape or index filter. Size and stop are computed when a symbol's turn starts,
  from the "stocks in play" risk design (Zarattini/Barbon/Aziz): vol-scaled stop
  width (1.5×30-min vol, clamped 0.8–2.5%), risk-based sizing ($12/stop distance,
  ≤$1.5k). Exits are the same for both sides, mirrored (`ActivePosition.side`),
  and broker-managed by default (`TTR_NATIVE_EXITS`) with the X5 exit ladder
  (`TTR_EXIT_LADDER`, default on; `ladder_stop`): at 0.05×stop past the all-cost break-even IB's
  adjustable stop moves the stop there (a plain stop; to the level the entry sent, priced off its limit, which the
  algo records as the stop, a restart reading it from the open order's `adjustedStopPrice`), at +0.5×stop the software locks +0.25×stop,
  from +1.5×stop a trail 0.5×stop behind, widened in tiers from 3.3×stop (only ever tighter: each trail starts no looser than the lock it replaces, `trailStopPrice`; a move
  waits for `cancel_confirmed`, the old stop restored if the new one fails; ST10 keeps its +0.5×stop arm). Without the
  ladder: an IB adjustable stop that IB converts at +0.5×stop into a trail from break-even after all
  costs (1×stop behind the best price), a short a tick past that all-cost line instead
  (`TTR_SHORT_BE_AT_COST`, default on: pre-registered XS1, +0.159 R per short in its judge; with the ladder on,
  shorts take the ladder's own 0.05×stop break-even step); no short entry on a name
  under SEC Rule 201, unknown counted as restricted (`TTR_SKIP_SSR_SHORTS`, default on since 2026-12-12: those shorts
  netted less than the rest on its real trades, tune and judge days); software widens the trail in tiers. The whole position rides it:
  the mini-profit scale-out is off by default (`SCALE_OUT_FRACTION = 0`; it
  lost more in backtests, its order fee being a third of its gain at this
  size). Set to 0.5 it adds a half-size take-profit at +0.5×stop joining the
  stop's OCA group after the fill. The software ladder (all-cost break-even
  at +0.5×stop, trail at +1×stop) is the fallback.
  A turn warm-up A/B (no entry in a turn's first 60 s) ran on paper 2026-11-30..12-01 and was
  removed: turns lasted a median 62 s, not the 180 s it assumed (a new test needs new code).
  Short time stop `TTR_SHORT_TIME_STOP` (seconds, default 600; 0 = off; ST10,
  which passed its forward judge on paper 12-02..12-08) closes a
  short that hasn't reached the break-even arm by then; longs have no time stop. Cooldown 10 min after losers, 5 min after winners
  (in memory: a restart clears them). The lean must be new
  (`TTR_FRESH_LEAN_BELOW`: the 5-read mean seen inside ±0.25 during the
  symbol's turn before it crosses the threshold), so a book that has been
  standing on one side doesn't pass for a signal.
  Flip exit (off by default, `TTR_FLIP_EXIT=1` on): up to `TTR_FLIP_LINES`
  depth lines read the books of held positions in profit, and a book leaning
  against one (3-read mean ≥ 0.5, latest ≥ 0.35: strong, but short) closes
  it at once if that keeps more than `TTR_FLIP_MIN_PROFIT` after fees. In
  backtests it about doubled the loss at book edges from 0 to 0.2 (many $2
  wins, twice the commissions).
  `TTR_RECORD_BOOKS=1` (pinned in its `run_env`) saves every book the algo
  reads in the recorder's format to `backtest/data/book_ttr/` (off in
  backtests). Size and loss limit are settable per run (`TTR_RISK_PER_TRADE`,
  `TTR_MAX_NOTIONAL`, `TTR_DAILY_LOSS_LIMIT`). On restart an IB
  adjustable stop already converted to a trail (reported as `FIX PEGGED`) is
  adopted as the position's trail.
  Sessions are switchable per run (`TTR_SESSIONS`, any of RTH/EXT/OVERNIGHT,
  default RTH; dashboard Start dialog): positions carry across adjacent enabled
  sessions and are flattened before the enabled block ends. Outside RTH: half
  risk, 0.3% spread gate, session-routed limits, software stop / trail off
  the live touch; broker and software protection hand over at session
  changes. Guards: price ≥ $2 (`TTR_MIN_PRICE`), exchange-listed stock/ADR/ETF
  only (no OTC/pink; leveraged and inverse ETFs trade like any stock); no cap
  on open positions; daily loss limit read from today's fills (survives
  restarts; live accounts only, none when `/health` reports `paper_trading`),
  no entry when fees exceed 40% of its risk (`TTR_MAX_FEE_RISK`) or within
  5 min of a session change, 15-min back-off after an unfilled entry; re-checked when a signal fires. Each closed trade is
  journaled (`logs/top_trade_rate_journal.csv`, old file kept as `.bak-*` when the
  columns change) with side, entry imbalance, real fills + commissions, R multiple
  and MFE/MAE (from 1-min bars, each minute's print range clipped to its BID_ASK bar: highest
  ask / lowest bid; a close noticed after a restart without fills keeps the excursion tracked
  while it was managed, since its exit time is unknown), including trades that closed while the algo was
  stopped (`closed_while_stopped`).
- `soxl_after_fall_algo.py` — SOXL after a falling day (`SOXL_RULE=after_fall`, default since 2026-12-28; the key and the
  file keep their old names). The morning after QQQ closed more than 0.6% lower (`FALL_PCT`; IB's daily bars, both sessions must
  be there) it looks once, 10:00-10:10: SOXL's last price before 10:00 above its own 9:30 open = ~$1,000 bought, held overnight,
  sold from the next session's 9:30, a day later each time QQQ fell that much again (closes unreadable: sold at 9:45). Never
  SOXS; one entry a day; the day's own fills say whether it traded or bought today, so a restart keeps no file. Software stop 8%
  under the entry in every session, resting disaster stop at IB (`SOXL_DISASTER_STOP_PCT`; off in the script, 10% in its paper
  `run_env`): a GTC stop-limit (limit `SOXL_DISASTER_LIMIT_PCT`, 2%, under it) that IB works 04:00-20:00, cancelled and confirmed
  before every software exit, kept by a restart. A night gap goes through both. About 30 trades a year. Evidence: +113 bp a trade
  before costs on 186 unseen trades 2019-24, every year positive (t 2.0); 2026-09..11 lost $207 on 9.
  `SOXL_RULE=momentum` = the regime switch it replaced (SOXL / SOXS by 9/21 EMA + 6-min ROC, 1.5% to enter, 0.2% against to
  stay, 30-min minimum hold, stop 3%, all sessions): its regime reads 04:00-20:00 bars only (`SOXL_NIGHT_BARS=1` adds the night
  session), and missing, too few or old bars (> 5 min) are an unknown regime: no entry, no regime exit, only the stop.
  Outside RTH it uses session-configured marketable limit orders (overnight routes by `app/core/orders/routing.py`). Each exit, a
  disaster stop's included, logs `pnl=` = IB's realized P&L of its closing fills after both commissions (`fills.exit_realized`,
  read by `scripts/pnl_check.py`; an `est.` from the position's average cost until IB reports it).
- `opening_range_breakout_algo.py` — 9:30–9:45 opening range on liquid
  high-beta names (`ORB_SYMBOLS`, default TSLA/NVDA/AMD/META/QQQ/SPY); buys the
  first volume-confirmed breakout above the range high, sizes off fixed dollar
  risk with the stop at the range midpoint, ratchets to break-even after all
  costs at +1R and
  trails at +2R. One attempt per symbol per day (saved in `logs/orb.day.json`, `utils.day_state`,
  so a restart keeps it; without the file, today's ORB buys in the fills stand in); entries end 11:30; flat 5 min
  before the close (a quote read before each close so its arrival quote is stamped
  for `execq`; a close that fails puts a stop back at once, the break-even one once ratcheted, or takes over
  the stop still working, and is retried next cycle: the cycle stops at 16:00). A restart adopts its longs with the stop or trail already
  working (never a second one). Its exit line logs `realized=` at the closing fills' average
  (`fills.read_exit_fill`: a close just sent waits up to ~5 s for its fills; the last position price seen,
  `~@ ... est.`, only if they don't arrive), which
  `scripts/pnl_check.py` reads. Research option `ORB_UNIVERSE_SCAN` (off by default): the
  day's universe is the top `ORB_UNIVERSE_TOP` (20) of an IB scan (e.g.
  `SCAN_stVolumeVsAvg5min_DESC`, stocks in play) at 09:46, filtered like the
  Scan Recorder, so it backtests on the recordings unchanged.
- `vwap_breakout_algo.py` — VWAP breakout on deep-liquidity index ETFs (`VWAP_SYMBOLS`, default SPY/QQQ; the key
  keeps its old name; until 2026-12-25 it bought dips below VWAP). Every 30 min from 10:00 it looks at the minute that
  has just closed (`look_at`): outside the usual range for that time of day (`usual_moves`: mean |close / open - 1| over
  14 sessions, from 30-min bars, around today's open and yesterday's close) and on the same side of the session VWAP it
  enters in that direction, long or short, ~$5,000 (at $1,000 the minimum commission costs more than the rule earns);
  last entry look 15:00. The broker stop sits at VWAP and moves at each look, only closer (`_move_stop`, cancel
  confirmed first); a close past it at a look, or 5 min before the close, ends the trade. A look unreadable for 3 min is
  skipped. A broker-stop exit logs `realized=` at the stop's fills (`fills.exit_fill`, read by `scripts/pnl_check.py`;
  the last price seen, `est.`, only before they arrive). On unseen days (SPY / QQQ 2022-24) it beat the old rule,
  +7.5 against -0.6 bp a trade before costs; on IVV / DIA, 2024-12..2026-12, it about breaks even.
  QQQM on trial on paper since 2026-12-27 (even at Tiered over the same two years; on QQQ after costs +9.5% a year 2020-26, but -2.7% in
  2009-14 and -17% in 2005-09).
- `gap_continuation_algo.py` — overnight-gap continuation. At 10:00 it ranks
  the TOP_TRADE_RATE scanner names (or `GAP_SYMBOLS`) by overnight gap (open
  vs previous close, daily bars) and sells the 5 largest gap-downs of ≥ 1%
  (`GAP_TOP_N`) short. Gap-ups aren't bought since 2026-12-25 (`GAP_LONGS=1` buys them; `GAP_SHORTS=0`
  = no shorts): over 2022-26 both sides with a 1-ATR stop lost ~$4.60 a trade, this came out even. Fixed $1,500 per position (`GAP_NOTIONAL`;
  risk-based sizing made positions too small for the $1 minimum commission),
  broker disaster stop three 14-day ATRs away (`GAP_STOP_ATR`; tighter stops and trails did worse
  in backtests), flat 5 min before the close (a quote read before each close
  so its arrival quote is stamped for `execq`), one entry pass a day (none
  if started after 10:30; saved in `logs/gap_continuation.day.json`, so a restart in the window runs no
  second one; without the file, one of its own fills since 10:00 today stands in). On restart it adopts its positions with the stop
  already working. An exit (stop or close) logs `realized=` at its closing fills (`fills.read_exit_fill`,
  SLD for a long, BOT for a short, waited for up to ~5 s after a close; read by `scripts/pnl_check.py`),
  the stop level or the last price seen (`~@ ... est.`) only if they don't arrive. Backtest evidence is 17 days only (see the runbook).
  Research option `GAP_UNIVERSE_SCANS` (off by default, e.g.
  `HIGH_OPEN_GAP,LOW_OPEN_GAP`): the universe is the top `GAP_UNIVERSE_TOP`
  (20) of each IB scan, filtered like the Scan Recorder, so backtests on the
  recorded scans see what the live algo would; no universe if any scan
  failed / wasn't recorded. No leveraged or inverse products (`GAP_SKIP_LEVERAGED`, default on since
  2026-12-15, `0` = off; it beat the shipped config on mean, spread and worst day of daily net on the recorded scan days):
  an ETF / ETN whose IB long name reads like one (`is_leveraged`) is passed over for the next
  gapper. Research option `GAP_SKIP_SSR_SHORTS=1` (off by default): a gap-down
  short under SEC Rule 201 (`client.ssr()` True, or None = unknown) is skipped for the next
  candidate. Research options (off by default) `GAP_BE_ATR` (at +a ATR an IB adjustable stop moves to
  break-even after all costs, no trail) and `GAP_BASKET_GIVEBACK` (the day's positions as one basket: net-of-costs
  open P&L arms at `GAP_BASKET_ARM` x the summed stop risk, then all close after that share of its peak is given
  back). `GAP_EXIT_MOC` (default on since 2026-12-12, `0` = off; it netted more than the 15:55 close in the backtest on the recorded scan days):
  at 15:45 (close-shifted) a market-on-close order per position joins its stop's
  OCA group (the entry bracket then carries `oca_type` 3, as the MOC: IB rejected every MOC joined to a
  type-1 group on 12-14, its first day, "Invalid OCA handling method"), so the closing
  auction takes the exit; a refused / cancelled MOC or a position without a
  known group closes at 15:55, and one the auction left is closed after hours from
  2 min after the close. Any position held after the close (a failed 15:55 close
  included) has its close resent every cycle, overnight too, until a positions read
  that answered shows it flat (booked only then); nothing is sent while CLOSED.
- `news_algo.py` — paper runs `NEWS_RULE=drift` (`DriftNewsAlgo`, pinned in `run_env` since 2026-12-29, at the
  user's request although it FAILED its test, research R137: -$9.34 a trade on an unseen year): reads `/news/feed`, so a
  results filing of any listed company counts, plus results / guidance headlines of `NEWS_SYMBOLS`; 15 min after it
  (every session, overnight too; a shut market: 15 min after it opens), if the stock less SPY rose >= 0.25 of its mean daily range since before the news, buys ~$1,000
  (long only, $5+, $20M a day, at most 25, never `NEWS_EXCLUDE` or a held stock), GTC broker stop-limit 10% under (IB works it 4:00-20:00; overnight `stop_failed` watches), sold 15:55 the
  third session after; state in `logs/news_sentiment.open.json`. The backtester serves no news feed (it can't run drift).
  The script's default stays `NEWS_RULE=quick` (`QuickNewsAlgo`, research R125): a
  headline must name the company (ticker in capitals or IB's longName without suffixes), words are matched whole,
  price-move words (surges, jumps ...) and, for banks, ratings words are ignored, retellings dropped; on paper it
  watches its first eight and the 100 random liquid stocks of that test (`algo_service.NEWS_UNIVERSE`), the latter
  shared with the scanner algos (`SHARED_SYMBOLS`: first come, first served, each passes over a held stock); bought 15 min
  after the headline (never one first seen 20 min or more after it), -3% software stop, no trail, out at 15:55, regular session only. No edge: it loses less than
  the rule before. `make_algo` picks the class, for the backtester too. What follows is the old rule
  (`NEWS_RULE=trail`): trades fresh, materially bullish news
  (`NEWS_SYMBOLS`, default AAPL/MSFT/NVDA/AMZN/META/TSLA/GOOGL/AMD) off the IBKR
  news feed. Polls `/news/headlines`, scores each with an earnings-aware
  lexicon (`score_sentiment`, report wording weighted heavier), and opens a
  long on an unseen headline scoring ≥ the enter threshold. Only reacts to
  news breaking while it runs (existing headlines are baselined as seen).
  Downside is capped by a software stop; the trailing stop is withheld until
  +$3/share is banked, then armed with its floor pinned at `entry + $3`
  (locks the gain, ratchets up only). RTH uses a real broker TRAIL order;
  pre/after-hours (and overnight) run the same trail in software and exit via
  session-configured marketable limits, since native stops don't fill outside
  RTH. Strongly bearish fresh news force-exits a holding; an exit that only
  partly fills keeps the remainder tracked and retries every tick. Its exit line logs
  `pnl=` at the closing fills, also for a close by the broker trail or by hand (`fills.exit_fill`;
  the last price seen, `est.`, only before they arrive), which `scripts/pnl_check.py` reads. Runs RTH,
  extended, and overnight. The models are the backend's, shared by every algo (below, News
  analysis): `NEWS_FINBERT=1` logs FinBERT's score of every fresh headline; `NEWS_REQUIRE_FINBERT=1` (on in its
  `run_env`) makes the quick rule buy only when FinBERT scores the headline 0.5 or higher too (R134: -$2.42 against
  -$2.60 a trade on 596 stocks, still a loss); `NEWS_SECOND_LOOK=1` (on in `run_env`, untested on past data) puts a
  bullish headline FinBERT doubts to Claude at purchase time (about 3 a day). The words are `utils/news_words.py`. Opt-in filters (off by default): `NEWS_SESSIONS`
  (entry sessions), `REQUIRE_NAME` (the headline must name the company: IB
  files peer stories under a symbol) and `DEDUPE_JACCARD` (skip retellings of
  a story scored in the last 24 h). **No edge** (2026-11-23; kept running on
  paper so the platform keeps exercising it): backtests on 6 months of IB headlines (Jun-Aug tune: defaults -$413 after
  fees on 205 trades; the filtered $3k variant +$25 on 27 Sep-Oct trades,
  t 0.1).
- `etf_dual_momentum_algo.py` — Antonacci-style dual momentum (GEM) on the
  Moskowitz/Ooi/Pedersen time-series momentum evidence: hold the risk ETF
  (`DM_RISK_SYMBOLS`, default SPY vs EFA) with the best 12-month return while
  it beats the T-bill proxy (BIL), else rotate to the defensive ETF (IEF). One
  ~$2k position decided daily in the last 20 minutes before the close with a
  hysteresis margin; a handful of trades a year, no stop by design (the
  absolute-momentum filter is the risk control). Holds across sessions. A rotation
  sell logs `realized=` = IB's realized P&L of its fills after both commissions (`fills.read_order_realized`,
  read by `scripts/pnl_check.py`; an `est.` against IB's average cost until IB reports it).
  `DM_LOOKBACKS` ranks on the mean of several returns (sessions) and
  `DM_MARGIN` sets the switching margin; the defaults are the best tested so
  far, `42,126,252` (2 / 6 / 12 months) and 1% (`backtest/results/dm_cadence`:
  beat the 12-month / 0.5% rule in the 2008-16 tune and on 7 of 10 unseen
  pairs in the 2017-26 judge); `DM_LOOKBACKS=` (empty) with `DM_MARGIN=0.005`
  is the classic 12-month rule. Seven more changes were tried on 12-28 (monthly decision, T-bills when bonds are
  weak, ...; R126, `research/judges/dm_judge.py`): the best of them failed on 1989-2002 and 2017-26, so the rule
  stays. Its live score reads TRADES bars, without dividends (BIL about 0%), where the tests have them in; neither
  is clearly better (R127), so it is left as it is.
- `rsi_pullback_algo.py` — Connors RSI(2) mean reversion on index ETFs
  (`RSI_SYMBOLS`, default SPY/QQQ/IWM/XLK/EFA/EWA/EWC): in 15:50–15:57, buys
  ~$2k of a symbol above its 200-day average whose 2-day RSI (today's price
  last) is under 10; sells in the same window once it is back above its
  5-day average or after 10 sessions. Sales first, then the lowest RSI first until `RSI_MAX_POSITIONS`
  (10) are held (`to_buy`). No stop by design; holds overnight. On paper 34 ETFs since 2026-12-25 (six
  before), at most $20,000 at once: over drift +$0.2 to +$0.3 a day better than the six in 2008-19 and
  2020-26, far inside luck, for four times the money: paper only.
- `low_close_rebound_algo.py` — the night after a bad close: when SPY closed in the lowest quarter of its regular-session range
  and VIX at 20 or more (yesterday's daily bars, both must be there), the `LCR_PLACES` (5) of `LCR_SYMBOLS` (25 large stocks,
  eleven of them ORB's until 2026-12-28) with the highest 60-session beta to SPY, `LCR_NOTIONAL` ($2,000) each, bought 10:00-10:30
  and sold from the next session's 9:30, sales first, then a new purchase if the signal holds again. The plan is made from 9:40;
  every stock's bars must have been read until 10:05, then 80%. No state file (the day's fills say what was bought today), no
  stop by design. Evidence: its 61-stock form passed on unseen 2022-26 (+$10.30 a day on $20,000, t 2.0, 5 of 5 years); this form
  +$6.07 on $10,000, about what QQQ at the same beta made, $4.26 of it on days the SOXL algo bought too (46 of 134).
- `month_end_treasury_algo.py` — month-end Treasury drift (Hartley & Schwarz 2019): `METR_NOTIONAL`
  ($9,000) of `METR_SYMBOL` (VGIT; IEF is dual momentum's) bought in the closing auction of T-3
  (`METR_HOLD_DAYS`; T = the month's last trading day) and sold in the closing auction of T, MOC orders at
  15:45 (close-shifted). One entry a month, saved under its entry day in `logs/month_end_treasury.day.json`
  before it is sent; booked after the close from the order, or from the account's position when the backend
  no longer knows the order; a refused or unfilled entry skips the month. The exit falls back to marketable
  limits until flat, and a position outside its holding days is sold in the next regular session. No stop by
  design. Evidence: +14.8 bp a month gross over T-bills 2019-26 (seen data); its test on IEF was a near miss.
- `pairs_stat_arb_algo.py` — Gatev/Goetzmann/Rouwenhorst pairs trading with an
  Avellaneda-Lee z-scored hedged spread on cointegrated ETF pairs
  (`PAIR_SYMBOLS`, default XLK:QQQ and EWA:EWC). |z| ≥ 2 opens
  long-cheap/short-rich at equal dollars per leg; exits on convergence
  (|z| ≤ 0.5), a structural-break z-stop (3.5), a combined-leg dollar stop, or
  a 15-day time stop; a missed second leg is unwound immediately (what the unwind leaves is
  tracked one-legged and closed next cycle; a restart adopts a single owned leg the same way). Every fill that
  shrinks one of its positions (pair closes, trims, residual closes, hedge cuts) logs
  `realized=` = IB's realized P&L of that order's fills after both commissions (`fills.read_order_realized`),
  which `scripts/pnl_check.py` reads; an `est.` against IB's average cost until IB reports it, or when the
  order also opened shares.
  Off on paper since R119 (`PAIR_ETF=0` in `run_env`): no new ETF pair, a held one keeps its exits.
  Market-neutral, holds multi-day, needs a margin account that can short the
  ETFs.
  Residual book (on by default, `PAIR_RESIDUAL=0` off): Avellaneda & Lee's
  stock-vs-sector-ETF s-score. Once a day in 15:50-15:57 (moved by early
  closes) each stock of `PAIR_RESIDUAL_UNIVERSE` (`ETF:S1|S2,...`; default 61
  large caps under XLF / XLE / XLV / XLY / XLP / XLU / XLB, free of the other
  paper algos' symbols) is fitted on its last 60 daily (adjusted) returns vs its
  ETF's: beta, cumulative residual X, AR(1) of X, usable only if it reverts
  within ~30 days; s = (X - m) / sigma_eq with today's quote mid as the close.
  |s| > `PAIR_RESIDUAL_ENTRY_S` (1.5) opens the stock against its residual
  (`PAIR_RESIDUAL_NOTIONAL`, $2,000), a long closes above s -0.5, a short below
  +0.75, either on an unusable fit; a side opens only when VIX closed at `PAIR_RESIDUAL_MIN_VIX` (20) or more the
  session before (R119: 2017-26 net +$4,027 vs -$5,454 without, t 0.68; no VIX bar = nothing opens); each ETF hedge is -sum(beta x stock $) of
  the stocks held after the day's orders, re-sized past 5%. The book is the
  algo's owned positions, so a restart resumes it. Evidence
  (`backtest/results/al1`, 20 y daily, 90 names): the pre-registered tune pick
  (k 1.5, 2007-2016 net Sharpe +0.29, mostly 2008) FAILED its 2017-2025 judge
  (Sharpe -0.37, 4 of 9 years positive); on paper at the user's request.
- `turn_day_algo.py` — `OFI_RULE=turn` (`TurnDayAlgo`, default since 2026-12-28; key and file keep their names): on SOXX, every
  5 min from 10:30 to 15:00, goes with today's direction, long or short, once the price is > 0.6 mean daily ranges from yesterday's close, yesterday
  went < 0.3 ranges that way and the last 10 min went against it by > 0.06; $5,000, one trade a day (its own fills say so), stop at yesterday's
  close from the first fill, out 15:55. No Level 2. Evidence: +$1.11 a day on 2023-07..2024-11, +$2.13 on 2024-12..2026-12 (backtester, Tiered), not
  significant, 2026 lost; the scalper lost ~$26 a day. `make_algo` picks the class, for the backtester too.
  `OFI_RULE=book` (`OrderFlowImbalanceAlgo`) = the old rule, a Cont/Kukanov/Stoikov Level 2
  microstructure scalper (default symbol SPY): polls `/market/depth`
  every 2s, computes depth-weighted bid/ask imbalance plus the Stoikov
  microprice, and scalps long when the book is persistently buy-imbalanced.
  Small target/stop, imbalance-flip and time exits, resting broker disaster
  stop, daily trade/loss caps (realized before fees, as the running total counts it; read from today's own
  fills at startup, so a restart keeps both), flat 10 min before the close; a book unchanged for
  `OFI_MAX_BOOK_AGE` (10 s, from `age_s`) is no read: no entry, the scalp's checks use the quote. Requires an IBKR
  Level 2 depth subscription (ArcaBook/TotalView). `OFI_RECORD_BOOKS=1` (pinned
  in its `run_env`) saves every book it reads to `backtest/data/book_ofi/` in the
  recorder's format (off in backtests), so new signals can be replayed on the
  real books of the symbol it trades.

- `option_regime_algo.py` — regime-driven defined-risk options on liquid ETFs
  (`OPT_SYMBOLS`, default SPY/QQQ/IWM/GLD/TLT), RTH, held for weeks. Per
  symbol it takes the first strategy of the regime's recommendation +
  alternatives that is in `OPT_STRATEGIES` (default `bull_call_spread` alone, so it trades uptrends
  only: it lost least on modelled prices, R117-R118, and nothing had an edge; also the other verticals, iron condor,
  long options; no calendars, stock-backed strategies or cash-secured puts),
  previews one unit, and if its max loss exceeds `OPT_RISK_PER_TRADE` ($300)
  narrows the spread (`_narrow`: the further-OTM leg of each vertical pair
  moves toward the other along that expiration's own strikes, to the widest common width
  that fits, found by halving) before
  sizing by max loss. Gates: live data and live option quotes, no preview
  warnings, crossing cost ≤ 15% of premium, reward:risk ≥ 0.20 credit / 0.50
  debit, fees ≤ 15% of target; caps: one trade per underlying, 4 open,
  $1,200 summed max loss, 2 new a day, daily loss limit, no same-day
  re-entry, and no entry where foreign option positions exist. All legs go
  as one combo limit (25% from mid toward natural, cancelled after 2 min,
  retried 30 min later at 50%). Exits: 50% of max profit (+100% of debit for
  long options), stop at 50% of max loss on two consecutive marks,
  `OPT_EXIT_DTE` (10) days before expiry, regime flip against the bias;
  closes are the reversed legs with escalating concessions. It keeps its own
  trade book (`logs/option_regime.trades.json`, resumes after a restart) and
  reconciles it with `/options/positions` every cycle (gone → dropped, fewer
  units → shrunk, missing leg → unwound short legs first); it uses
  `BackendClient(owner=..., ledger=False)` — tagged `algo:option_regime` but
  no share ledger, which is keyed by stock symbol. Journal:
  `logs/option_regime_journal.csv`. Tested end to end against the real app
  over a fake IB (`tests/strategies/test_option_regime.py`).

- `agent_desk_algo.py` — the agents' process (`backend/agents`, its README): a collect loop puts new filings about
  listed companies (8-K, 6-K, Schedule 13D) into the inbox (`backtest/data/agent_inbox/`, a JSON file each; news counts for one trading day,
  `fresh_since`; never from the simulator). Claude studies them one at a time, the stock that moved most first, after a small model
  (`config.TRIAGE`) sorted out the routine ones
  (`Account.screen` and `room` refuse before a study costs money; `Account.background` adds the volume,
  trend, implied volatility and short-sale state the backend measures anyway), opens a position for 1 to 10
  trading days or passes, and reviews each position once a day from 10:00. A watch loop beside it, never held up by a
  model that thinks: `Account.sync` every 15 s, `guard()` every minute (one GTC stop for exactly the shares held), the
  `stop_failed` backstop, and the close at 15:50 (close-shifted) of the last day. After each close it scores the forecasts that are over
  (`agents/score.py`; every study ends in one, a pass too). `logs/agent_desk.book.json` holds the
  positions with their reasons, written before each order goes out: a lost answer or a crash is settled from the account
  a minute later. Closes sell its own shares only (`fill_limit`). Without access to Claude it only watches what it holds
  (nothing held: it doesn't start). Stage `idea`: `preflight.py` doesn't expect it to run. Paper only
  (`order_tags.paper_only`); tests over whole simulated days in `tests/agent_desk/test_agent_desk_algo.py`.
- `futures_trend_algo.py` (key `futures_trend`) — SHADOW, places no orders: after CME's close (17:30 ET) it fetches the eight
  markets' contracts (`futures_data.fetch`), runs `backtest/daily/futures_trend.py` (long/short trend over 63 / 126 / 252 sessions, USD
  170k, whole micro contracts) and logs what it would hold, the next trades and its P&L since 2026-12-28. No state file; each
  day's decision is written once to `backtest/data/futures_shadow/<day>.csv`, the forward record. The rule
  FAILED its 2011-2026 test (t 0.60, needed 2.13); there is no futures order code yet.

- `release_reader_algo.py` (key `agent_releases`) — Claude reads results 8-Ks (item 2.02) of stocks that moved 1.5+ daily ranges
  (`agents/release.py`; 16:05-19:50, 6:00-9:20, 9:35-11:00) and takes a side until the next close; a side of 54%+ is traded
  (`config.RELEASE_LIMITS`: $1,000, stop 3 ranges, no cap on positions, paper only). Outside RTH `Account.enter` sends a limit
  order, then a GTC stop-limit (`TradeLimits.extended`); no stop works 20:00-04:00. `Idea.patient` = retried for 5 min, and a
  Rule 201 short rests above the bid. Evening positions are held overnight. The watch / score / flatten loops are
  `agents/trader.py` `Trader`, shared with the desk. Every call is scored, traded or not. Tests: `tests/agent_desk/test_release_orders.py`,
  `tests/agent_desk/test_release_reader.py`.

All algos can run at once on the one paper account: `algo_service.PAPER_SYMBOLS`
gives each a set of stocks no other trades (IB nets an account's shares by
symbol), pinned through each entry's `run_env`, and the scanner-driven ones
exclude all of those (`TTR_EXCLUDE`, `GAP_EXCLUDE`). The 3 depth lines are split
one each to top trade rate and the Book Recorder (the third is free since order flow's new rule). A script run
by hand uses its own defaults, which do overlap: start from the dashboard.

Run (backend must be up), or use Start / Stop / Stop & flatten on the
dashboard:

```bash
python backend/algo/top_trade_rate_algo.py
python backend/algo/soxl_after_fall_algo.py
python backend/algo/opening_range_breakout_algo.py
python backend/algo/vwap_breakout_algo.py
python backend/algo/gap_continuation_algo.py
python backend/algo/news_algo.py
python backend/algo/etf_dual_momentum_algo.py
python backend/algo/pairs_stat_arb_algo.py
python backend/algo/rsi_pullback_algo.py
python backend/algo/month_end_treasury_algo.py
python backend/algo/low_close_rebound_algo.py
python backend/algo/turn_day_algo.py
python backend/algo/option_regime_algo.py
python backend/algo/agent_desk_algo.py          # Claude decides; paper only, needs requirements-agents.txt
python backend/algo/futures_trend_algo.py       # shadow: what the futures trend rule would hold; no orders
python backend/algo/release_reader_algo.py      # Claude reads results releases; paper only, up to $1 a day of Claude
python backend/algo/tools/book_recorder.py      # no trading: records Level 2 books (see Backtesting)
python backend/algo/tools/quote_recorder.py     # no trading: records quotes in every session, and 1-s quotes of what ttr holds (see Backtesting)
python backend/algo/tools/memory_recorder.py    # no trading, no IB: free memory + processes over 300 MB with who started them, every minute (10 s while tight); after midnight posts the day's summary to Discord (#alerts if memory got tight, else one #highlights line), keeps 3 days (MEMREC_KEEP_DAYS)
python backend/algo/tools/scan_recorder.py      # no trading: records IB scanner results (see Backtesting)
python backend/algo/tools/discord_notifier.py   # no trading: fills, hourly highlights, alerts to Discord (webhooks in .env)
python backend/algo/tools/discord_notifier.py note "text"   # one status note to #claude-updates
```
