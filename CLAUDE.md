# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Algorithmic trading platform using IBKR (Interactive Brokers) with ib_async Python library.

## Tech Stack

**Backend:**
- FastAPI for REST API
- ib_async for IBKR connectivity
- Python 3.x

**Frontend:**
- React 19 + Vite, Tailwind CSS v4 (semantic theme tokens, dark default +
  light), TanStack Query (polling/mutations), lucide-react icons
- TradingView chart widget for the selected symbol

**MCP Server:**
- MCP server (mcp SDK 2.x `MCPServer`, stdio) for Claude Code integration,
  launched by Claude Code from `.mcp.json` (not by `start.sh`)
- Exposes trading operations as MCP tools (orders incl. bracket, cancel /
  cancel-all, open orders, order status, executions, P&L, quotes, positions).
  It calls the services in-process with its own IB session on client id +
  `IB_CLIENT_ID_OFFSET` (default 100); several can run at once (one per
  Claude app window / Claude Code session), each taking the first free id of
  101-110 (`IB_CLIENT_ID_POOL`; error 326 fails over immediately). Tool inputs
  are validated with the same pydantic request models as the REST API.
  `get_status` reports connection/client id, live market data (it probes its
  own feed), session, and which algos run and which symbols they own; orders
  placed through MCP are tagged `manual:mcp` and never adopted by an algo.
  After changing backend code, restart the Claude app (⌘Q) — its MCP servers
  keep running the code they started with

## Project Structure

```
backend/
  ├── app/           # FastAPI application code (api/ core/ models/ services/)
  ├── algo/          # Standalone trading algos (HTTP clients of the backend)
  │   └── README.md  # Algo runbook: strategies, risk rules, on/off operations
  ├── tests/         # pytest suite (API wiring + algo strategy behavior)
  ├── main.py        # FastAPI entry point
  ├── mcp_server.py  # MCP server for Claude Code
  └── config.json    # IBKR connection settings
frontend/            # React + Vite frontend
start.sh             # Start/stop all services
.env                 # Optional IB_MODE / IB_HOST / IB_PORT / IB_CLIENT_ID overrides
```

## Development Commands

```bash
# Install dependencies (runtime / +dev tooling)
pip install -r requirements.txt
pip install -r requirements-dev.txt

# Run FastAPI development server
fastapi dev backend/main.py

# Start/stop backend + frontend (the MCP server is launched by Claude Code)
./start.sh start
./start.sh stop

# Run the test suite (no IBKR needed: mocked backend + in-process ASGI)
pytest

# Lint / format (config in ruff.toml)
ruff check backend
ruff format backend
```

## Configuration

- Connection settings in `backend/config.json`
- Optional overrides in `.env` (copy from `.env.example`): `IB_MODE`
  (paper_trading | live_trading), `IB_HOST`, `IB_PORT`, `IB_CLIENT_ID`,
  `IB_CLIENT_ID_OFFSET`
- IBKR connection via TWS/Gateway (login happens there, not in this app). The
  backend reconnects automatically if TWS/Gateway is down or restarts;
  `GET /health` reports `ib_connected` and the active `mode`
- Competing sessions: IBKR streams a username's market data to one session
  at a time, and a paper login borrows the live login's data — so the IBKR
  mobile app on the same username silently degrades TWS to delayed/frozen
  data. The backend detects it (errors 10197 / 162 "different IP address",
  or a delayed `SPY` reference quote; probed on startup and from `/health`)
  and reports `market_data.live` in `/health`; quotes carry `data_type` and
  `live`. Algos call `BackendClient.market_data_live()` before every entry
  and before acting on software stops, and pause while it's false. Best
  avoided altogether with a second IBKR username for the phone

## Backend Layout (`backend/app/`)

- `core/`: `ib_connection` (single IB session + auto-reconnect, `ib_request`
  timeout wrapper — every IB request goes through it, timeout → 504; tracks
  TWS↔IB server connectivity codes 1100/1101/1102), `market_data` (shared,
  ref-counted market-data/depth subscriptions per conId with a short linger —
  never call `reqMktData`/`reqMktDepth` directly: ib_async clobbers reqIds on
  overlapping requests and tickers keep stale values after cancel),
  `polling` (`poll_until`), `ticks` (`round_to_tick`: every order price is
  snapped to $0.01 at or above $1 and $0.0001 below), `contracts`
  (qualified-contract cache), `market_calendar` (RTH/EXT/OVERNIGHT/CLOSED
  with NYSE holidays and early closes, `session_end`, and `close_shifted` so
  close-anchored times like a 15:55 flatten become 12:55 on a 13:00 early
  close; shared with the algos), `errors`
  (typed errors), `config`
- `services/`: `market_service` owns all market data (price/quote/depth/
  history/shortable); `order_service` only places/tracks orders;
  `position_service` closes positions (first cancels resting orders on the
  exit side — e.g. protective stops — and re-reads the size; then RTH market
  order, otherwise a marketable limit off bid/ask, routed to `OVERNIGHT` in
  the overnight session)
- `api/`: thin routes. Every response is `{"success": true, "data": ...}`;
  errors are `{"success": false, "detail": ...}` with the status from the
  service's typed error (400 bad request, 404 not found, 422 validation with a
  string `detail` plus `errors` list, 503 not connected / no market data,
  504 IB timeout, 500 otherwise). Order `action` must be BUY/SELL
  (case-insensitive) and symbols are upper-cased at the API boundary

## Core Features

**Backend API:**
- Account profile and portfolio info endpoints
- Order placement with multiple types (market, limit, stop, trailing stop)
  - Limit orders accept `outside_rth`, `tif`, `exchange` (e.g. `OVERNIGHT`), and
    `wait_fill` for extended/overnight-hours execution
  - Stop / trailing-stop orders accept `tif` (e.g. `GTC`) and `outside_rth`
  - Bracket orders (`POST /orders/bracket`): limit entry + stop-loss + optional
    take-profit submitted atomically (children go live on entry fill, OCA);
    `wait_fill` blocks on the entry like limit orders. Optional broker-side
    exit management: `oca_type` (explicit OCA type for the exit legs, e.g. 2 =
    reduce the others on fill) and `stop_adjust_trigger_price` /
    `stop_adjust_stop_price` / `stop_adjust_trailing_amount` (IB adjustable
    stop: at the trigger IB moves the stop, or converts it to a $-trail).
    TWS resizes attached children to the parent's quantity and renames
    bracket OCA groups, so a *partial* take-profit is a separate limit order
    (`POST /orders/limit` with `oca_group` / `oca_type`) joining the stop's
    group as reported by `GET /orders/{id}` (`ocaGroup`). ib_connection syncs
    TWS-owned order fields (OCA group, trail/adjustment state) back into
    ib_async's trades, which it doesn't do itself
  - Closing a fractional position closes the whole shares and reports
    `fractionalRemainder` (IB rejects fractional API orders, error 10243); a
    fraction-only position is a 400, left untouched
- Order tracking: list open orders (`GET /orders/open`), one order's status /
  fills / rejection messages (`GET /orders/{order_id}`), today's executions with
  commissions (`GET /orders/executions`), cancel by id
  (`POST /orders/cancel/{order_id}`), and a global kill switch
  (`POST /orders/cancel-all`)
- Account P&L: daily / unrealized / realized per account (`GET /account/pnl`)
- Position management including bulk exit functionality
- Market data: current price (`GET /market/price/{symbol}`), live bid/ask quote
  (`GET /market/quote/{symbol}`, returns `bid`/`ask`/`last`/`spread_pct` for
  marketable-limit pricing and spread gating), historical bars
  (`GET /market/history/{symbol}`), and Level 2 order-book depth
  (`GET /market/depth/{symbol}`, top-N `bids`/`asks` price levels via SMART
  depth — requires an IBKR market-depth subscription such as NYSE ArcaBook or
  Nasdaq TotalView). Price falls back to the latest historical bar
  close when no live/delayed snapshot is available (e.g. outside RTH)
- News: subscribed providers (`GET /news/providers`), historical headlines for a
  symbol (`GET /news/headlines/{symbol}`, newest first, optional `provider_codes`
  / `total_results`), and full article bodies
  (`GET /news/article/{provider_code}/{article_id}`). Headlines require IBKR
  news-feed subscriptions; sentiment scoring lives in the algos, not the backend

- Algo monitor: `GET /algos/` lists every algo with whether it's running
  (pid marker `backend/algo/logs/<key>.pid`, written by `run_logger`) and a
  summary of its latest run log (events classified as order/fill/exit/risk/
  skip/error, logged realized P&L, symbols filled); `GET /algos/{key}/log`
  tails that log. `POST /algos/{key}/start` launches the algo as a detached
  process (console output in `logs/<key>.console.log`; 400 if already running
  or if it exits immediately); `POST /algos/{key}/stop` sends SIGINT (stop,
  positions keep their broker stops) or, with `?flatten=true`, SIGUSR1 (the
  algo closes only its own positions, then exits). Every algo's `main()` is
  `algo_common.run_algo`, which handles those signals via `flatten_owned()`.
  `/health` also reports the market `session` and `ny_time`
- Order flow: `GET /market/flow/{symbol}?seconds=60` — buy- vs sell-initiated
  volume (Lee-Ready: quote rule against the prevailing bid/ask, tick test as
  fallback) from IB historical TRADES + BID_ASK ticks, unreported prints
  excluded; Level 1 data only. One request covers at most 1000 trades (~15 s
  on a mega-cap mid-session; `span_s` reports the coverage); cached 5 s.
  `anchor=last` ends the window at the last trade (closed markets)
- Relative volume: `GET /market/rvol/{symbol}` — today's volume so far vs the
  average up to the same time of day over the prior sessions of the last
  week (1-min RTH bars; `use_rth=false` includes extended hours); cached 60 s. Pure math in `app/core/order_flow.py`
- Contract facts: `GET /market/contract/{symbol}` returns `stockType`
  (COMMON / ETF / ADR ...), `industry` / `category` / `subcategory`,
  `primaryExchange` and `longName` (cached per symbol)

**Frontend (single-page trading desk, see `frontend/README.md`):**
- Mode/connectivity/session top bar with cancel-all and flatten-all kill switches
- KPI strip: net liq, P&L, leverage, open risk to stops, margin cushion
- Scanner watchlist + chart + order ticket (live quote, spread gate, bracket
  orders with risk-based sizing, one-click protective stop)
- Positions with stop-protection status and algo attribution, exposure chart,
  working orders and fills, algo status cards with a live log tail

## Trading Algos (`backend/algo/`)

Standalone algos run as separate processes but do **not** open their own IBKR
connection. They drive the always-running FastAPI backend over HTTP (default
`http://localhost:8000`, override with `BACKEND_URL`), so only the backend holds
the single IB session. This avoids the "TWS session connected from a different
IP address" error that occurs when multiple processes open IBKR connections.

Backend positions are each algo's source of truth for what is held, but an
algo only *manages* what it opened: every algo order is tagged
`algo:<key>` (IB `orderRef`, via the `X-Order-Ref` header that
`BackendClient(owner=...)` sends; the dashboard sends `manual:dashboard`,
MCP `manual:mcp`), and each algo keeps an ownership ledger
(`backend/algo/logs/<key>.owned.json`, `algo_common.OwnershipLedger`) of its
own fills, shrunk to the broker's holdings on every positions read. Restart
adoption (and SOXL/SOXS's holding check) uses `owned_positions()`, so a
position placed by hand — e.g. from the Claude app — never gets an algo's
stops, profit-taking or end-of-day flatten. `/algos` reports each algo's
`owned` symbols; open orders and executions carry `orderRef`.

Shared mechanics live in `algo_common.py`: `BackendClient` (the async HTTP
wrapper for the backend REST API — market data, positions, orders, cancels,
closes), `make_logger` (console + per-run file logs under `backend/algo/logs/`),
the `ema`/`rsi` indicator math, and the `now_ny` US-Eastern clock. Strategy
logic, session gating, and position management stay in each algo file.

All algos price marketable limits off the live bid/ask (`/market/quote`), skip
entries when the spread is too wide to pay for, and follow a cancel-then-place
convention for protective stops (never two live SELL stops on one position).
The RTH entry algos (ORB, VWAP, top trade rate, order flow) enter through
`BackendClient.buy_with_stop`: an IB bracket (`POST /orders/bracket`, no
take-profit) so the protective stop is live the instant the entry fills; the
stop is priced off the limit (worst-case fill), resized on partial fills, and
replaced if IB rejected it.

- `top_trade_rate_algo.py` — polls the TOP_TRADE_RATE scanner, ranks candidates
  (activity + trend/VWAP), opens guarded longs. Risk design per the published
  "stocks in play" research (Zarattini/Barbon/Aziz): vol-scaled stop width
  (1.5×30-min vol, clamped 0.8–2.5%), risk-based sizing ($12/stop distance,
  ≤$1.5k). Mini-profit ladder: at +0.5×stop sell half at the bid + breakeven
  the rest; at +1×stop trail the runner (stop-width tiers). Stall time-stop
  45 min; cooldown 30 min after losers, 10 min after winners. Sessions are
  switchable per run (`TTR_SESSIONS`, any of RTH/EXT/OVERNIGHT, default RTH;
  dashboard Start dialog): positions carry across adjacent enabled sessions
  and are flattened before the enabled block ends. Outside RTH: half risk,
  0.3% spread gate, session-routed limits, software stop / half take-profit /
  trail off the live bid; broker and software protection hand over at
  session changes.
  Exits are broker-managed by default (`TTR_NATIVE_EXITS`): half take-profit
  at +0.5×stop plus an adjustable stop IB converts there into a trail from
  entry (0.66×stop behind the high); software widens the trail in tiers.
  Guards: price ≥ $5, exchange-listed stock/ADR only (no ETFs, no OTC/pink),
  SPY+QQQ above VWAP and rising, ≤4 open / ≤2 new per scan / 1 per industry
  category, 15-min back-off after an unfilled entry, time-of-day relative
  volume ≥ 1.5× (also half of the activity score), and right before entry
  ≥ 55% buyer-initiated volume over ≥ 20 trades in the last minute
  (`TTR_MIN_RVOL`, `TTR_FLOW_CONFIRM`). Each closed trade is
  journaled (`logs/top_trade_rate_journal.csv`) with entry features, real
  fills + commissions, R multiple and MFE/MAE.
- `soxl_soxs_momentum_algo.py` — momentum regime switch on the SOXL/SOXS pair
  (one side at a time or flat) across RTH, extended, and overnight sessions.
  Hysteresis (strong ROC to enter, weaker to stay) plus a 10-min minimum hold
  keep it from churning the spread on signal noise; the software stop is exempt
  from both. Outside RTH it uses session-configured marketable limit orders
  (overnight routes to the `OVERNIGHT` venue and requires overnight permission).
- `opening_range_breakout_algo.py` — 9:30–9:45 opening range on liquid
  high-beta names (`ORB_SYMBOLS`, default TSLA/NVDA/AMD/META/QQQ/SPY); buys the
  first volume-confirmed breakout above the range high, sizes off fixed dollar
  risk with the stop at the range midpoint, ratchets to breakeven at +1R and
  trails at +2R. One attempt per symbol per day; entries end 11:30; flat by 15:55.
- `vwap_reversion_algo.py` — mean reversion on deep-liquidity index ETFs
  (`VWAP_SYMBOLS`, default SPY/QQQ): buys closes stretched ≥2σ below the running
  session VWAP with a washed-out fast RSI, targets VWAP−0.25σ, broker stop
  2.5σ below entry, 60-min time stop. Entries 10:00–15:00; flat by 15:55.
- `news_sentiment_algo.py` — trades fresh, materially bullish news
  (`NEWS_SYMBOLS`, default AAPL/MSFT/NVDA/AMZN/META/TSLA/GOOGL/AMD) off the IBKR
  news feed. Polls `/news/headlines`, scores each with an earnings-aware lexicon
  (`score_sentiment`, report wording weighted heavier), and opens a long on an
  unseen headline scoring ≥ the enter threshold. Only reacts to news breaking
  while it runs (existing headlines are baselined as seen). Downside is capped by
  a software stop; the trailing stop is withheld until +$3/share is banked, then
  armed with its floor pinned at `entry + $3` (locks the gain, ratchets up
  only). RTH uses a real broker TRAIL order; pre/after-hours (and overnight) run
  the same trail in software and exit via session-configured marketable limits,
  since native stops don't fill outside RTH. Strongly bearish fresh news force-
  exits a holding. Runs RTH, extended, and overnight.
- `etf_dual_momentum_algo.py` — Antonacci-style dual momentum (GEM) on the
  Moskowitz/Ooi/Pedersen time-series momentum evidence: hold the risk ETF
  (`DM_RISK_SYMBOLS`, default SPY vs EFA) with the best 12-month return while it
  beats the T-bill proxy (BIL), else rotate to the defensive ETF (IEF). One ~$2k
  position decided daily near the close with a hysteresis margin; a handful of
  trades a year, no stop by design (the absolute-momentum filter is the risk
  control). Holds across sessions.
- `pairs_stat_arb_algo.py` — Gatev/Goetzmann/Rouwenhorst pairs trading with an
  Avellaneda-Lee z-scored hedged spread on cointegrated ETF pairs
  (`PAIR_SYMBOLS`, default XLK:QQQ and EWA:EWC). |z| ≥ 2 opens
  long-cheap/short-rich at equal dollars per leg; exits on convergence
  (|z| ≤ 0.5), a structural-break z-stop (3.5), a combined-leg dollar stop, or a
  15-day time stop; a missed second leg is unwound immediately. Market-neutral,
  holds multi-day, needs a margin account that can short the ETFs.
- `order_flow_imbalance_algo.py` — Cont/Kukanov/Stoikov Level 2 microstructure
  scalper on `OFI_SYMBOLS` (default SPY): polls `/market/depth` every 2s,
  computes depth-weighted bid/ask imbalance plus the Stoikov microprice, and
  scalps long when the book is persistently buy-imbalanced. Small target/stop,
  imbalance-flip and time exits, resting broker disaster stop, daily trade/loss
  caps, flat by 15:50. Requires an IBKR Level 2 depth subscription
  (ArcaBook/TotalView).

Run (backend must be up):

```bash
python backend/algo/top_trade_rate_algo.py
python backend/algo/soxl_soxs_momentum_algo.py
python backend/algo/opening_range_breakout_algo.py
python backend/algo/vwap_reversion_algo.py
python backend/algo/news_sentiment_algo.py
python backend/algo/etf_dual_momentum_algo.py
python backend/algo/pairs_stat_arb_algo.py
python backend/algo/order_flow_imbalance_algo.py
```
