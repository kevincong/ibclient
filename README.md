# Interactive Brokers Trading Platform

Full-stack algorithmic trading platform for Interactive Brokers: a FastAPI
backend that owns the single IBKR session, a React frontend, standalone
trading algos that drive the backend over HTTP, and an MCP server for
Claude Code integration.

## Architecture

```
┌────────────────┐   ┌─────────────────────┐
│ React frontend │   │ Trading algos (x4)  │      backend/algo/
│ localhost:5173 │   │ separate processes  │
└───────┬────────┘   └──────────┬──────────┘
        │ HTTP                  │ HTTP
        ▼                       ▼
┌───────────────────────────────────────────┐    ┌──────────────┐
│ FastAPI backend (localhost:8000)          │←──→│ TWS/Gateway  │
│ holds the ONE IBKR API session            │ IB │ 7497 paper   │
└───────────────────────────────────────────┘    │ 7496 live    │
┌───────────────────────────────────────────┐    │              │
│ MCP server (Claude Code tools)            │←──→│              │
│ separate process, own IB client id        │    └──────────────┘
└───────────────────────────────────────────┘
```

The design rule: **only the backend talks to IBKR** for trading and market
data. Frontend and algos are HTTP clients, which avoids TWS session conflicts
and keeps risk state in one place. (The MCP server is an optional separate
process with its own connection; it adds `IB_CLIENT_ID_OFFSET`, default 100,
to the configured `client_id` so it never collides with the backend.)

## Features

- **REST API** for account info, orders (market / limit / stop / trailing
  stop, with outside-RTH and overnight-venue support), positions with bulk
  exit, live quotes (bid/ask/spread), historical bars, and IBKR market
  scanners
- **Four trading algos** (scanner momentum, SOXL/SOXS regime switch, opening
  range breakout, VWAP mean reversion) — see the
  [algo runbook](backend/algo/README.md)
- **React frontend**: TradingView charts, order entry, position monitoring,
  one-click exit-all
- **MCP server** exposing trading operations as Claude Code tools
- **Test suite** that exercises API wiring and full strategy behavior against
  a mocked backend — no IBKR connection needed

## Prerequisites

- Python 3.10+
- Node.js 16+ (for frontend)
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
```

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

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET  | `/health` | Health check |
| GET  | `/account/profile` | Account summary (net liq, cash, buying power) |
| GET  | `/account/portfolio` | Portfolio with P&L details |
| GET  | `/market/price/{symbol}` | Current price (falls back to last bar close) |
| GET  | `/market/quote/{symbol}` | Live `bid`/`ask`/`last`/`spread_pct` |
| GET  | `/market/history/{symbol}` | Historical bars (`bar_size`, `duration`, `use_rth`) |
| POST | `/orders/market` | Place market order |
| POST | `/orders/limit` | Place limit order (`outside_rth`, `tif`, `exchange`, `wait_fill`) |
| POST | `/orders/stop` | Place stop order |
| POST | `/orders/trailing-stop` | Place trailing stop (percent, optional initial stop) |
| POST | `/orders/quick` | Quick order for the configured dollar amount |
| GET  | `/orders/open` | List live orders |
| POST | `/orders/cancel/{order_id}` | Cancel a live order |
| GET  | `/positions/` | Current positions |
| POST | `/positions/close/{symbol}` | Close one position (extended-hours aware) |
| POST | `/positions/close-all` | Close all positions (extended-hours aware) |
| GET  | `/watchlist/` | List configured watchlists |
| GET  | `/watchlist/{name}` | Symbols in a watchlist |
| GET  | `/watchlist/most-active` | IBKR MOST_ACTIVE scanner |
| GET  | `/watchlist/top-trade-rate` | IBKR TOP_TRADE_RATE scanner |
| POST | `/watchlist/reload` | Reload watchlists from config |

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
  │   ├── algo_common.py # shared BackendClient, indicators, logging, clock
  │   ├── analysis/      # post-trade run reviews
  │   └── README.md      # algo runbook (strategies, risk rules, operations)
  ├── tests/             # pytest suite (API wiring + strategy behavior)
  ├── main.py            # FastAPI entry point
  ├── mcp_server.py      # MCP server for Claude Code
  └── config.json        # IBKR connection + watchlist config
frontend/                # React + Vite (see frontend/README.md)
start.sh                 # start/stop backend, frontend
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

**"Client id already in use"** — two processes are connecting with the same
`client_id`. The MCP server offsets its id by `IB_CLIENT_ID_OFFSET` (default
100); if you run two backends, give each its own `IB_CLIENT_ID`.

**"TWS session connected from a different IP"** — something besides the
backend opened an IBKR session. Trading algos must go through the backend
REST API, never connect directly.

**Orders rejected outside RTH** — IBKR rejects plain market orders in
extended hours. Use limit orders with `outside_rth: true` (the close
endpoints and algos already handle this).

## License

MIT
