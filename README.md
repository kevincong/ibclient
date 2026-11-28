# ibclient: an Interactive Brokers trading platform

Full-stack algorithmic trading platform for Interactive Brokers (IBKR): a
FastAPI backend that owns the single IBKR session, a React dashboard,
standalone trading algos that drive the backend over HTTP, a backtester, and
an MCP server so Claude can look at and operate the account.

> **Read this first.** This is research software, provided as is, with no
> warranty (see [License](#license)). It is not financial advice. Trading can
> lose more than you put in. Most of the bundled algos are experiments, and
> their paper results (kept in [backend/algo/README.md](backend/algo/README.md))
> are mixed: none is a proven money maker. **Run everything on an IBKR *paper*
> account first, for weeks, and treat any step toward live trading as your own
> decision, not something this project makes for you.**

## Contents

- [What you get](#what-you-get)
- [How the pieces fit](#how-the-pieces-fit)
- [Setup guide](#setup-guide) — IBKR account, TWS settings, install, first run
- [Discord notifications](#discord-notifications-optional)
- [Claude, phone and research loop](#claude-phone-and-the-research-loop-optional)
- [Runbook](#runbook) · [API](#api-endpoints) · [Testing](#testing) · [Docker](#docker) · [Troubleshooting](#troubleshooting)

## What you get

- **REST API**: account and P&L, orders (market / limit / stop / trailing /
  bracket with IB adjustable stops and OCA, quick orders), order status,
  executions, cancel / cancel-all, positions with safe closes (cancels resting
  exits first, whole shares only), quotes with a live/delayed flag, history,
  Level 2 depth, order flow, relative volume, contract info, news, scanners
- **Options**: chains, quotes with greeks, a trend × volatility regime
  classifier that recommends a strategy (long calls/puts, verticals, iron
  condors and butterflies, straddles/strangles, calendars, cash-secured puts;
  for shares held: covered calls, protective puts, collars), previews with max
  profit/loss, breakevens, probability of profit and liquidity warnings,
  sizing by a dollar risk budget, one-order combo placement, closes and rolls,
  and a guard against leaving short calls uncovered
- **Trading algos** (eleven, ten on stocks and one on options) — see the
  [algo runbook](backend/algo/README.md). Each only manages positions it
  opened (ownership ledger + IB `orderRef` tags), pauses when market data
  isn't live, and can be started, stopped or stopped-and-flattened from the
  dashboard. Their lifecycle stage and evidence are shown on each algo card
- **Backtester** that runs the unmodified algos on simulated time against
  real 1-minute bars ([backend/backtest/README.md](backend/backtest/README.md))
- **Dashboard** (React + Tailwind): KPIs, scanner watchlist, chart, order
  ticket with risk sizing, options panel, positions with stop protection,
  orders and fills with their source, algo monitor with live logs, backtest
  and scorecard panels, kill switches — see [frontend/README.md](frontend/README.md)
- **MCP server** for the Claude app / Claude Code, including `get_status`
  (connection, live data, which algos own which symbols)
- **Discord notifier**: fills, an hourly summary and immediate alerts on your phone
- **Test suite** that runs without IBKR

## How the pieces fit

```
┌────────────────┐   ┌─────────────────────┐
│ React frontend │   │ Trading algos       │      backend/algo/
│ localhost:5173 │   │ separate processes  │
└───────┬────────┘   └──────────┬──────────┘
        │ HTTP                  │ HTTP
        ▼                       ▼
┌───────────────────────────────────────────┐    ┌──────────────┐
│ FastAPI backend (localhost:8000)          │←──→│ TWS/Gateway  │
│ holds the ONE IBKR API session            │ IB │ 7497 paper   │
└───────────────────────────────────────────┘    │ 7496 live    │
┌───────────────────────────────────────────┐    │              │
│ MCP server(s) (Claude app / Claude Code)  │←──→│              │
│ own IB session, client id 101-110         │    └──────────────┘
└───────────────────────────────────────────┘
```

The design rule: **only the backend talks to IBKR** for trading and market
data. Frontend and algos are HTTP clients, which avoids TWS session conflicts
and keeps risk state in one place. (The MCP server is an optional separate
process with its own connection: client id + `IB_CLIENT_ID_OFFSET` (100),
taking the first free id of 101-110 so several can run at once.)

## Setup guide

Plan on about an hour the first time, most of it IBKR account steps. Steps 1-2
are outside this repo; the project itself only needs a running TWS or Gateway.

### What you need

| Need | Notes |
|---|---|
| An IBKR account | A funded account is **not** required for paper trading, but IBKR opens the paper account from a live-account application, which takes a few days to approve |
| TWS (Trader Workstation) or IB Gateway | Download from IBKR, stable or latest. Gateway is lighter; TWS has windows you can watch |
| Python 3.14+ | The code uses 3.14 syntax, older interpreters can't import it |
| Node.js 20.19+ or 22.12+ | Dashboard only (Vite 8) |
| macOS or Linux | Developed on macOS; `start.sh` is a shell script. On Windows use WSL |
| A US-equity data subscription | Without real-time data, quotes come back delayed and the algos refuse to enter (see step 2) |

### 1. IBKR: a paper account

1. Open an account at [interactivebrokers.com](https://www.interactivebrokers.com)
   (the paper account is created from it).
2. In Client Portal go to **Settings → Account Settings → Paper Trading Account**
   and create it. IBKR gives it its own username (often a `DU…` account number).
   Log in to TWS with *that* username (or, in recent TWS versions, with your
   live username and the **Paper Trading** toggle on the login window).
3. Note the account number shown in TWS's title bar: paper accounts start with
   `DU`. Every safety check in this project's runbook relies on that.

### 2. IBKR: market data subscriptions

Paper accounts have no market data of their own: they borrow your live
account's subscriptions. In Client Portal open **Settings → Account Settings →
Paper Trading Account** and enable *Share real-time market data subscriptions
with paper trading account*, then subscribe on the live account under
**Settings → Market Data Subscriptions**. IBKR renames and re-bundles these
now and then, so match by function; most are a few dollars a month and some
are waived by commissions:

| You want | Subscribe to something like | Without it |
|---|---|---|
| Real-time US stock quotes, bars, scanners (needed by every stock algo) | A US equity bundle, e.g. *US Securities Snapshot and Futures Value Bundle* plus the NYSE / NASDAQ / AMEX Level 1 packages | Quotes are delayed or frozen; algos pause entries |
| Level 2 depth (top trade rate, order flow imbalance, Book Recorder) | *NASDAQ TotalView* and / or *NYSE ArcaBook* | `/market/depth` is empty; those algos can't trade |
| US options quotes and greeks (option regime algo, options panel) | *OPRA (US Options Exchanges)* | Only delayed option quotes; the algo won't trade |
| News headlines | A news provider, e.g. *Dow Jones* | `/news/*` is empty; the news algo has nothing to read |

IBKR allows **100 simultaneous streaming market-data lines** and **3
simultaneous Level 2 books** per account. The backend budgets lines
(`IB_MAX_MKT_LINES`, `IB_MAX_DEPTH_LINES` below) so its algos stay inside them,
but TWS watchlists and the IBKR mobile app on the same username count too.

> **One login at a time.** IBKR streams market data to one session per
> username. If the IBKR mobile app (or Client Portal) is signed in on the same
> username as TWS, TWS silently falls back to delayed data and history and
> scanner requests fail. The dashboard shows a red banner when that happens.
> Use the app's *Log Out* (closing it isn't enough), or give the phone its own
> username (Client Portal → Settings → Users & Access Rights).

### 3. TWS / IB Gateway settings

Log in to **paper** TWS, then open **File → Global Configuration** (Gateway:
**Configure → Settings**) and set:

| Where | Setting | Value | Why |
|---|---|---|---|
| API → Settings | Enable ActiveX and Socket Clients | **on** | Lets this project connect at all |
| API → Settings | Read-Only API | **off** | If on, every order is rejected |
| API → Settings | Socket port | **7497** (TWS paper) | Must equal `port` in `backend/config.json`. Defaults: TWS 7497 paper / 7496 live; Gateway 4002 paper / 4001 live |
| API → Settings | Allow connections from localhost only | **on** | Nothing outside this machine can reach the API |
| API → Settings | Trusted IPs | `127.0.0.1` | Prevents a confirmation popup on every connect |
| API → Settings | Master API client ID | leave **empty** | Each process uses its own client id (see below) |
| API → Precautions | Bypass Order Precautions for API Orders | **on** (paper) | Otherwise TWS can stop on a popup (e.g. size limit warning) and the API order just waits |
| Lock and Exit | Auto restart (not auto log off) | **on**, pick a time | TWS restarts itself nightly and logs back in without you; the backend reconnects on its own |

Keep TWS (or Gateway) logged in and running whenever you use the project.
Each process gets its own *client id*: the backend uses `client_id` from
`config.json` (1), MCP servers take the first free id of 101-110. If you see
"client id already in use" (TWS error 326), see Troubleshooting.

### 4. Install the project

```bash
git clone https://github.com/kevincong/ibclient.git
cd ibclient
python3.14 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt      # runtime
pip install -r requirements-dev.txt  # + test / lint tools (optional)
cd frontend && npm install && cd ..
```

`start.sh` and the MCP config both expect the virtualenv at `.venv/` in the
repo root, so create it there.

### 5. Configure

`backend/config.json` ships set to paper trading (TWS port 7497). Change
`port` there if you use IB Gateway (4002) or a different socket port.

Optional overrides go in a `.env` file (git-ignored; start from
`cp .env.example .env`). You do **not** need `.env` for a first run. The
settings you may want:

| Variable | Meaning |
|---|---|
| `IB_MODE` | `paper_trading` (default) or `live_trading`: which `config.json` section to use |
| `IB_HOST`, `IB_PORT`, `IB_CLIENT_ID` | Override the selected section |
| `IB_MAX_MKT_LINES` | Streaming quote lines this process may hold (backend 50, MCP server 10; IBKR's total is 100) |
| `IB_MAX_DEPTH_LINES` | Level 2 books this process may hold (IBKR's total is 3) |
| `DISCORD_WEBHOOK_*` | Discord notifier channels, see [below](#discord-notifications-optional) |

IBKR login credentials are **never** read or stored by this project: you log
in to TWS yourself. Don't put passwords in `.env`.

### 6. Start it and check it

With TWS logged in to your paper account:

```bash
./start.sh start        # backend on :8000, dashboard on :5173; output in logs/
curl -s localhost:8000/health
```

A healthy answer contains `"status":"healthy"`, `"ib_connected":true`,
`"mode":"paper_trading"`, an account starting with `DU`, and (during market
hours) `"market_data":{"live":true,...}`. If not, jump to
[Troubleshooting](#troubleshooting). Open **http://localhost:5173**; the top bar
shows mode, TWS and live-data status and the session clock. Interactive API
docs are at `http://localhost:8000/docs`. `./start.sh stop` / `restart` /
`logs` do what they say. (Without `start.sh`: `fastapi dev backend/main.py`
and `cd frontend && npm run dev`.)

### 7. First paper order

In the dashboard pick a liquid symbol (e.g. SPY), size a small bracket order in
the order ticket and send it during regular hours (09:30-16:00 New York). Watch
it appear under working orders, then fill, then close it from the positions
table. This proves the whole path: dashboard → backend → TWS → exchange.

### 8. Trading algos (optional)

Start them from the dashboard's algo cards (**Start / Stop / Stop &
flatten**) or `POST /algos/{key}/start`. The dashboard sets each algo's own
symbols so no two algos trade the same name; a script run by hand
(`python backend/algo/<name>_algo.py`) uses its own defaults, which overlap.
Start with one, watch it for a few sessions, and read its section in
[backend/algo/README.md](backend/algo/README.md) first: it lists what it
trades, its risk rules and when to turn it off. Every algo prices off the live
quote, skips wide spreads, and pauses when data isn't live.

## Discord notifications (optional)

The Discord notifier posts to your phone: every fill, an hourly summary
(04:00-20:00 New York on trading days: health, P&L per algo, positions and
whether each has a stop) and immediate alerts (TWS disconnected, data lost,
missing or doubled stop, an algo died, new errors in a log). It places no
orders. A restart or redeploy doesn't alert: backend / TWS / algo-stopped
alerts wait 3 minutes (`DN_GRACE_SECONDS`).

Make a **private** server just for yourself:

1. In Discord, **+ (Add a Server) → Create My Own → For me and my friends**.
2. Create four text channels: `fills`, `highlights`, `alerts`, `claude-updates`.
3. For each channel: ⚙ **Edit Channel → Integrations → Webhooks → New Webhook →
   Copy Webhook URL**. It looks like `https://discord.com/api/webhooks/<id>/<token>`.
4. Paste the four URLs into `.env`, with no quotes or spaces:

   ```
   DISCORD_WEBHOOK_FILLS=https://discord.com/api/webhooks/...
   DISCORD_WEBHOOK_HIGHLIGHTS=https://discord.com/api/webhooks/...
   DISCORD_WEBHOOK_ALERTS=https://discord.com/api/webhooks/...
   DISCORD_WEBHOOK_CLAUDE=https://discord.com/api/webhooks/...
   ```

   Treat them as secrets: anyone holding a URL can post to that channel. A
   channel whose URL is empty is skipped, so you can start with just `alerts`.
5. Start the notifier: **Data recorders → Discord Notifier → Start** on the
   dashboard, or `python backend/algo/utils/discord_notifier.py`.
6. Test it: `python backend/algo/utils/discord_notifier.py note "hello"` posts
   to `claude-updates`.
7. On your phone install the Discord app and set notifications per channel:
   *alerts* on for everything, *fills* and *highlights* as you like.

Options (`.env`, defaults shown): `DN_POLL_SECONDS=5`,
`DN_HIGHLIGHT_HOURS=4,21`, `DN_REALERT_MINUTES=30`, `DN_GRACE_SECONDS=180`.

## Claude, phone and the research loop (optional)

**Claude app / Claude Code (MCP).** [Claude Code](https://claude.com/claude-code)
reads `.mcp.json` and starts the `ibkr` MCP server with `.venv/bin/python`, so
Claude can read the account, quote, preview and place orders (always asking
you first) and see which algos own which symbols. For the Claude desktop app,
add the same server to its MCP config with the full path to `.venv/bin/python`
and `backend/mcp_server.py`. MCP servers run the code checked out when they
start: after pulling or switching branches, quit and reopen the app (⌘Q) or run
`/mcp` in Claude Code.

**Trade from your phone.**

The IBKR tools are a local MCP server, so the Claude phone app can't reach
them directly. Instead, run a Claude Code session on this Mac and drive it
from the phone with **Remote Control** — nothing is exposed to the internet.

```bash
./start.sh remote            # or: ./start.sh remote my-session-name
```

This starts `claude --remote-control` in the project (so it loads the `ibkr`
MCP server from `.mcp.json`) under `caffeinate`, which keeps the Mac from
sleeping while the session is open. Then open the Claude app on your phone,
find the session (named `ibkr-desk` by default) and trade as you would at the
desk: Claude checks `get_status` first, warns if an algo owns the symbol or
market data isn't live, and confirms before every order. Orders are tagged
`manual:mcp`, so the algos never adopt them. End the session with Ctrl+C.

Keep in mind:

- **The Mac, TWS/Gateway and the session must stay up.** On battery,
  `caffeinate -s` doesn't prevent sleep — keep it plugged in. TWS logs off /
  restarts daily; enable *Auto restart* in TWS (Configure → Lock and Exit) so
  it comes back without a manual login (the MCP server reconnects on its own).
- **Don't open the IBKR mobile app on the same username** while trading this
  way: IBKR gives market data to one session at a time, so TWS would fall
  back to delayed prices and the algos pause (the dashboard shows a red
  banner). Use a second IBKR username for the phone app if you need both.

**Hourly strategy research.**

`/ibclient-research` (`.claude/commands/ibclient-research.md`) runs one
research iteration:
1. Pick an untested idea.
2. Backtest it against the unchanged algo, tuning on earlier data and judging
   on later data.
3. Open a PR only if the change holds up out of sample after fees.

It keeps a log of what it tested, so ideas aren't retried. It can trade and
start or stop algos on paper, but it never touches a live account and never
merges PRs. To run it every hour, open Claude Code in the project and type:

```
/loop 1h /ibclient-research
```

The loop lives in that Claude Code session: it stops when the session or IDE
closes, and expires after 7 days, so run the command again after a restart.
Add a direction after the command name to steer it, for example
`/loop 1h /ibclient-research — first fetch 2 years of 1-min bars for SPY/QQQ`.
Results land in `backend/backtest/results/` and as PRs to review.

## Runbook

Commands used to operate the platform day to day, grouped by job. Run them
from the repo root unless a block says otherwise. `jq` is optional (`brew
install jq`); every check below also works without it by reading the JSON.

### Before acting on the account: is this paper?

```bash
curl -s localhost:8000/health | jq '{mode, accounts, session, ib_connected, ib_server_connected, live: .market_data.live}'
```

Anything that places, cancels or starts something needs `mode` =
`paper_trading` **and** an account starting with `DU`. If either is not so,
stop.

### Daily checks (any time)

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

### Start / stop algos (paper only)

```bash
curl -s -X POST localhost:8000/algos/top_trade_rate/start -H 'content-type: application/json' -d '{}'
curl -s -X POST localhost:8000/algos/top_trade_rate/stop                 # SIGINT: positions keep their broker stops
curl -s -X POST 'localhost:8000/algos/top_trade_rate/stop?flatten=true'  # closes only this algo's positions, then exits
```

Restart an algo (stop, wait ~10 s, start) after a PR that changes it or its
`run_env`, ideally while it holds nothing (`owned` = `{}`); a restart adopts
open positions, and after any restart with positions check its `protection`.

### Pick up merged PRs (deploy)

```bash
./start.sh deploy-check   # what a pull would change; refuses ignored paths, symlinks, local edits to incoming files
./start.sh deploy         # fast-forward main, restart backend + frontend, /health; prints RESTART TO APPLY lines
git log --oneline origin/main..origin/<branch>   # before deploying: commits of the merged branch left behind (should be empty)
```

Running algos keep running across a deploy and reconnect. Restart those listed
as `RESTART TO APPLY` and those whose code changed. MCP servers keep the old
code: reopen the Claude app (⌘Q) or run `/mcp`.

### After the close

```bash
scripts/after_close.sh                 # once per trading day, 16:05+ (13:05+ on an early close); ~20-40 min
scripts/after_close.sh 2026-11-27      # a given day; FORCE=1 to rerun (reconcile adds a tally row each run)
cd backend && PYTHONDONTWRITEBYTECODE=1 ../.venv/bin/python -m backtest scorecard   # again after 20:00: saves after-hours fills
```

`after_close.sh` checks paper first (writes `ABORT.txt` otherwise), then saves
today's fills (IB keeps today's only), ORB's reconcile row, the bars of every
name top trade rate ranked, the 5-second bars of its trade windows, the book
recorder's names and the recorded scans, and finally runs `scripts/pnl_check.py`
(the scorecard vs each algo's own logged P&L; `CHECK` lines need a look).
Output: `backend/backtest/results/after_close/<day>/`. Run the scorecard again
after 20:00 so after-hours fills (soxl) are saved: a day saved before its
after-hours close is flagged and its open lots are dropped from the trips.

```bash
curl -s 'localhost:8000/backtests/scorecard?day=2026-11-27' | jq '.data.rows[] | {algo, trades, net, fees, excluded, dropped}'
```

End-to-end tests on paper trade under the algo's tag: list their fills'
`execId`s in `backend/backtest/data/executions/excluded.json`
(`[{"execId": "...", "reason": "..."}]`) so the scorecard leaves them out.

### Phone: notifications and the conversation

```bash
python backend/algo/utils/discord_notifier.py note "text"   # one note to #claude-updates
./start.sh remote                                           # a Claude Code session the Claude phone app drives
```

The Discord Notifier (start it from the Data recorders list) posts every fill,
an hourly highlight (04:00-20:59 ET, trading days) and alerts; webhooks in
`.env` (see `.env.example`). To make an already running Claude Code session
reachable from the phone, type `/remote-control <name>` in it; the session
then appears in the Claude app's Code tab. Keep the Mac awake
(`caffeinate -ims`).

### Backtests and research data

```bash
cd backend
python -m backtest run top_trade_rate --set STOP_VOL_MULT=2.0
python -m backtest sweep top_trade_rate --grid STOP_VOL_MULT=1.0,1.5,2.0 --grid sim.edge=0,0.1,0.2
python -m backtest reconcile orb --data backtest/data/orbtoday --fetch   # today's sim vs real ORB fills
python -m backtest exits fetch --days 2026-11-27                          # 5-s bars of top trade rate's trade windows
python -m backtest exits replay --days 2026-11-24,2026-11-25 --ladder be=0.05,lock=0.5:0.25,trail=1.5,w=0.5
python -m backtest fetch --scans 2026-11-27 --ext --quotes --data backtest/data/scans_bars
python -m backtest fetch --news AAPL,NVDA,TSLA     # IB keeps ~6 months of headlines: run at least monthly
python -m backtest edge                            # the book's measured edge, from the recordings
python -m backtest calibrate                       # simulated vs recorded books
```

The full command list with every option is in [CLAUDE.md](CLAUDE.md)
(Development Commands) and [backend/backtest/README.md](backend/backtest/README.md).
Research output and scripts live in `backend/backtest/results/`, which is
git-ignored: it exists only on the machine that ran the research, so a fresh
clone starts without it (it is created by your own runs). Scripts there are
saved as `*.py.txt`: copy one outside `backend/` as `.py` to run it. A `.py` file created or changed under `backend/` reloads the live
backend (`fastapi dev` watches it).

### Work from a second machine (laptop)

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
   settings from [Setup guide](#setup-guide) step 3.
2. Clone the repo (same path as on the main machine if you can), then
   `python3.14 -m venv .venv && source .venv/bin/activate`, `pip install -r
   requirements.txt -r requirements-dev.txt`, `cd frontend && npm install`.
3. Copy `.env` and, if you use them, `private/` and the data folders above.
4. Run `pytest` to confirm the checkout works; run `./start.sh start` only if
   this machine is the one that will run things.

Scheduled jobs created inside a Claude Code session (loops, crons) don't move
between machines: recreate them on the machine where you run Claude.

### Develop and test a change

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

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET  | `/health` | Connection, mode, client id, session, `market_data` (live / blocked) |
| GET  | `/account/profile`, `/account/portfolio`, `/account/pnl` | Account summary, portfolio, daily/unrealized/realized P&L |
| GET  | `/market/price/{symbol}`, `/market/quote/{symbol}` | Price; bid/ask/last/spread with `data_type` and `live` |
| GET  | `/market/history/{symbol}` | Historical bars |
| GET  | `/market/depth/{symbol}` | Level 2 book (needs a depth subscription) |
| GET  | `/market/flow/{symbol}` | Buy- vs sell-initiated volume (Lee-Ready) |
| GET  | `/market/rvol/{symbol}` | Time-of-day relative volume |
| GET  | `/market/contract/{symbol}` | Stock type, industry, listing |
| POST | `/orders/market`, `/orders/limit`, `/orders/stop`, `/orders/trailing-stop`, `/orders/bracket`, `/orders/quick` | Place orders (tag with `X-Order-Ref`) |
| GET  | `/orders/open`, `/orders/executions`, `/orders/{id}` | Working orders, today's fills, one order |
| POST | `/orders/cancel/{id}`, `/orders/cancel-all` | Cancel one / kill switch |
| GET  | `/positions/` | Positions |
| POST | `/positions/close/{symbol}`, `/positions/close-all` | Close (session-aware, whole shares) |
| GET  | `/options/strategies`, `/options/chain/{symbol}`, `/options/quotes/{symbol}` | Strategy catalog + playbook, expirations/strikes, quotes with IV and greeks |
| GET  | `/options/regime/{symbol}`, `/options/recommend/{symbol}` | Trend/volatility regime and the strategy it calls for (built and priced) |
| POST | `/options/strategy/preview`, `/options/strategy` | Build (`auto` or a named strategy, optional `max_risk` sizing) / place it as one combo order |
| POST | `/options/order/preview`, `/options/order` | Price / place explicit legs, incl. closes and rolls (signed limit: + debit, - credit) |
| GET  | `/options/positions` | Option positions with strike, right, expiry, DTE |
| POST | `/options/positions/close/{conId}` | Close one option position with a limit order |
| GET  | `/news/providers`, `/news/headlines/{symbol}`, `/news/article/{provider}/{id}` | News |
| GET  | `/watchlist/`, `/watchlist/{name}`, `/watchlist/most-active`, `/watchlist/top-trade-rate` | Watchlists and scanners |
| GET  | `/algos/`, `/algos/{key}/log` | Algo status, owned symbols, log tail |
| POST | `/algos/{key}/start`, `/algos/{key}/stop?flatten=` | Start (optional `sessions`) / stop / stop & flatten |

Full interactive documentation at `/docs` when running.

## Project Structure

```
backend/
  ├── app/
  │   ├── api/           # FastAPI route handlers (thin, one file per domain)
  │   ├── core/          # config loading, IB connection singleton
  │   ├── models/        # Pydantic request models
  │   └── services/      # business logic talking to ib_async
  ├── algo/              # standalone trading algos (HTTP clients of the API)
  │   ├── utils/         # shared BackendClient, ledger, runtime, indicators,
  │   │                  #   logging, clock + the non-trading tools: book,
  │   │                  #   quote and scan recorders, Discord notifier
  │   └── README.md      # algo runbook (strategies, risk rules, operations)
  ├── tests/             # pytest suite (API wiring + strategy behavior)
  ├── main.py            # FastAPI entry point
  ├── mcp_server.py      # MCP server for Claude Code
  └── config.json        # IBKR connection + watchlist config
frontend/                # React + Vite (see frontend/README.md)
start.sh                 # start/stop/restart/deploy backend + frontend; remote (phone)
scripts/                 # after_close.sh (daily data routine), pnl_check.py
requirements.txt         # runtime dependencies
requirements-dev.txt     # test/lint dependencies
```

## Testing

```bash
pip install -r requirements-dev.txt
pytest
```

The suite runs without IBKR or a live backend: API tests exercise the real
FastAPI app over an in-process ASGI transport, and strategy tests drive each
algo's actual trading loop against a mocked backend REST API
(`backend/tests/conftest.py`).

Quick manual checks against a running backend:

```bash
curl http://localhost:8000/health
curl http://localhost:8000/market/quote/SPY
curl -X POST http://localhost:8000/orders/market \
  -H "Content-Type: application/json" \
  -d '{"symbol": "AAPL", "action": "BUY", "quantity": 10}'
```

## Docker

```bash
docker build -t ibkr-api .
docker run -d \
  --name ibkr-api \
  --network host \
  -v $(pwd)/backend/config.json:/app/backend/config.json \
  -v $(pwd)/.env:/app/.env \
  ibkr-api
```

`--network host` lets the container reach TWS/Gateway on localhost.

## Configuration

`backend/config.json`:

```json
{
  "quick_order_amount": 500,
  "paper_trading": { "host": "127.0.0.1", "port": 7497, "client_id": 1 },
  "live_trading":  { "host": "127.0.0.1", "port": 7496, "client_id": 2 },
  "default_mode": "paper_trading",
  "watchlists": {}
}
```

## Troubleshooting

**Connection refused** — TWS/Gateway not running, API not enabled, or the
port in `config.json` doesn't match TWS.

**"Client id already in use"** — MCP servers take the first free id of
101-110 automatically; if you run two backends, give each its own
`IB_CLIENT_ID`.

**Red "Another session is logged in" banner / "TWS session connected from a
different IP"** — the same IBKR username is logged in elsewhere (usually the
IBKR mobile app): live prices go delayed and history/scanner are refused, so
the algos pause. Use the app's *Log Out* (closing it isn't enough), or give
the phone its own IBKR username.

**MCP tools missing or stale in the Claude app** — its MCP servers run the
code that was checked out when they started. After pulling or switching
branches, quit and reopen the Claude app (⌘Q) or run `/mcp` in Claude Code.

**`/health` says `ib_connected: false` right after start** — TWS isn't logged
in, the API isn't enabled (step 3), or the port differs: TWS paper 7497, TWS
live 7496, Gateway paper 4002, Gateway live 4001. The backend keeps retrying,
so fixing TWS is enough; no restart needed.

**Quotes are delayed / `data_type` is not live / algos "paused"** — no
real-time subscription (step 2), or the same IBKR username is logged in
elsewhere (mobile app, Client Portal). Check `market_data` in `/health`.

**An order sits "PendingSubmit" and nothing happens** — TWS is showing a
confirmation popup. Click it away, and turn on *Bypass Order Precautions for
API Orders* (step 3) on paper.

**Every order is rejected** — *Read-Only API* is on in TWS (step 3), or the
account isn't allowed to trade that product (options, extended hours,
overnight need permissions in Client Portal).

**Orders rejected outside RTH** — IBKR rejects plain market orders in
extended hours. Use limit orders with `outside_rth: true` (the close
endpoints and algos already handle this).

## Going live

Nothing in this repo flips to live trading by itself. Live use means changing
`IB_MODE` / the port yourself and logging TWS in to a live account. Before you
do: run each algo you intend to use on paper for a long stretch, compare its
real fills and fees with its backtest expectation (the dashboard's scorecard
does this), start with the smallest size, and keep the kill switches (cancel
all, flatten all) in reach. You are responsible for what runs on your account.

## License

MIT, see [LICENSE](LICENSE). The software is provided "as is", without
warranty of any kind. Nothing here is investment advice.

