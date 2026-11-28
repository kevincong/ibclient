# Interactive Brokers Trading Platform

Full-stack algorithmic trading platform for Interactive Brokers: a FastAPI
backend that owns the single IBKR session, a React frontend, standalone
trading algos that drive the backend over HTTP, and an MCP server for
Claude Code integration.

## Architecture

```
┌────────────────┐   ┌─────────────────────┐
│ React frontend │   │ Trading algos (x8)  │      backend/algo/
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
taking the first free id of 101-110 so several MCP servers can run at once.)

## Features

- **REST API**: account and P&L, orders (market / limit / stop / trailing /
  bracket with IB adjustable stops and OCA, quick orders), order status,
  executions, cancel / cancel-all, positions with safe closes (cancels resting
  exits first, whole shares only), quotes with a live/delayed flag, history,
  Level 2 depth, order flow, relative volume, contract info, news, scanners
- **Options**: chains, quotes with greeks, a trend × volatility regime
  classifier (EMA/ADX trend, IV rank, squeeze) that recommends a strategy
  (long calls/puts, debit and credit verticals, iron condors and
  butterflies, straddles/strangles, calendars, cash-secured puts; for shares
  held: covered calls, protective puts, collars), previews with max
  profit/loss, breakevens, probability of profit and liquidity warnings,
  sizing by a dollar risk budget, one-order combo (BAG) placement, closes
  and rolls, and a guard against leaving short calls uncovered
- **Nine trading algos** (eight stock, one options) — see the [algo runbook](backend/algo/README.md).
  Each only manages positions it opened (ownership ledger + IB `orderRef`
  tags), pauses when market data isn't live, and can be started, stopped or
  stopped-and-flattened from the dashboard
- **Dashboard** (React + Tailwind): KPIs, scanner watchlist, chart, order
  ticket with risk sizing, an options panel (regime and suggested strategy,
  strategy builder, chain, payoff diagram, option positions), positions with
  stop protection, exposure, orders
  and fills with their source, algo monitor with live logs and session
  switches, kill switches — see [frontend/README.md](frontend/README.md)
- **MCP server** for the Claude app / Claude Code, incl. `get_status`
  (connection, live data, which algos own which symbols); usable from the
  phone via Remote Control (step 8)
- **Test suite** (266 tests) that runs without IBKR

## Prerequisites

- Python 3.14+
- Node.js 20.19+ or 22.12+ (for the frontend; Vite 8)
- Interactive Brokers account (paper or live)
- TWS (Trader Workstation) or IB Gateway running locally

## Quick Start

### 1. Clone and install

```bash
git clone <repository-url>
cd ibclient
pip install -r requirements.txt      # runtime
pip install -r requirements-dev.txt  # + test/lint tools (optional)
```

### 2. Configure the IBKR connection

Edit `backend/config.json` (paper trading on port 7497 is the default) and
copy `.env.example` to `.env` if you use credential-based tooling.

Phone notifications (optional): create a private Discord server with
channels for fills, highlights, alerts and Claude's notes, give each an
incoming webhook, and put the URLs in `.env` as `DISCORD_WEBHOOK_FILLS`,
`_HIGHLIGHTS`, `_ALERTS` and `_CLAUDE` (see `.env.example`). Then start the
**Discord Notifier** from the dashboard's Data recorders list: every fill,
an hourly summary on trading days and immediate alerts reach the Discord
phone app. It places no orders; details in `backend/algo/README.md`.

### 3. Start TWS or IB Gateway

Enable API connections: File → Global Configuration → API → Settings →
"Enable ActiveX and Socket Clients", and confirm the socket port matches
`config.json` (7497 paper / 7496 live).

### 4. Run the backend

```bash
fastapi dev backend/main.py
```

API at `http://localhost:8000`, interactive docs at `http://localhost:8000/docs`.

### 5. Run the frontend (optional)

```bash
cd frontend && npm install && npm run dev   # http://localhost:5173
```

### 6. Run everything at once

```bash
./start.sh start    # backend + frontend (Claude Code launches the MCP server via .mcp.json)
./start.sh stop
./start.sh restart
```

### 7. Run trading algos (optional)

With the backend up:

```bash
python backend/algo/top_trade_rate_algo.py
python backend/algo/soxl_soxs_momentum_algo.py
python backend/algo/opening_range_breakout_algo.py
python backend/algo/vwap_reversion_algo.py
python backend/algo/gap_continuation_algo.py
python backend/algo/news_sentiment_algo.py
python backend/algo/etf_dual_momentum_algo.py
python backend/algo/pairs_stat_arb_algo.py
python backend/algo/rsi_pullback_algo.py
python backend/algo/order_flow_imbalance_algo.py
python backend/algo/option_regime_algo.py
# non-trading tools (Data recorders list on the dashboard)
python backend/algo/utils/book_recorder.py
python backend/algo/utils/quote_recorder.py
python backend/algo/utils/scan_recorder.py
python backend/algo/utils/discord_notifier.py
```

or use **Start / Stop / Stop & flatten** on the dashboard's algo cards. Prefer
the dashboard (or `POST /algos/{key}/start`): it sets each algo's pinned
`run_env` (its own symbols, so no two algos trade the same name); a script run
by hand uses the script's defaults, which overlap.

Strategy details, risk conventions, and when to turn each algo on/off:
[backend/algo/README.md](backend/algo/README.md).

### 8. Trade from your phone (optional)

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

### 9. Hourly strategy research with Claude Code (optional)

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

**Orders rejected outside RTH** — IBKR rejects plain market orders in
extended hours. Use limit orders with `outside_rth: true` (the close
endpoints and algos already handle this).

## License

MIT
