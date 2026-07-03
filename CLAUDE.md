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
- React 19 + Vite
- TradingView real-time widget integration
- Support for multiple widgets on one page

**MCP Server:**
- FastMCP-based server for Claude Code integration
- Exposes trading operations as MCP tools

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
.env                 # Environment variables (credentials)
```

## Development Commands

```bash
# Install dependencies (runtime / +dev tooling)
pip install -r requirements.txt
pip install -r requirements-dev.txt

# Run FastAPI development server
fastapi dev backend/main.py

# Start/stop all services (backend, frontend, MCP server)
./start.sh start
./start.sh stop

# Run the test suite (no IBKR needed: mocked backend + in-process ASGI)
pytest

# Lint
python -m pyflakes backend/app backend/algo backend/tests backend/main.py
```

## Configuration

- Connection settings in `backend/config.json`
- Credentials in `.env` (copy from `.env.example`)
- IBKR connection via TWS/Gateway

## Core Features

**Backend API:**
- Account profile and portfolio info endpoints
- Order placement with multiple types (market, limit, stop, trailing stop)
  - Limit orders accept `outside_rth`, `tif`, `exchange` (e.g. `OVERNIGHT`), and
    `wait_fill` for extended/overnight-hours execution
- Order tracking: list open orders (`GET /orders/open`) and cancel by id
  (`POST /orders/cancel/{order_id}`)
- Position management including bulk exit functionality
- Market data: current price (`GET /market/price/{symbol}`), live bid/ask quote
  (`GET /market/quote/{symbol}`, returns `bid`/`ask`/`last`/`spread_pct` for
  marketable-limit pricing and spread gating), and historical bars
  (`GET /market/history/{symbol}`). Price falls back to the latest historical bar
  close when no live/delayed snapshot is available (e.g. outside RTH)
- News: subscribed providers (`GET /news/providers`), historical headlines for a
  symbol (`GET /news/headlines/{symbol}`, newest first, optional `provider_codes`
  / `total_results`), and full article bodies
  (`GET /news/article/{provider_code}/{article_id}`). Headlines require IBKR
  news-feed subscriptions; sentiment scoring lives in the algos, not the backend

**Frontend:**
- TradingView widgets for all stocks in IBKR watchlist
- Order entry for long/short positions
- One-click exit all positions

## Trading Algos (`backend/algo/`)

Standalone algos run as separate processes but do **not** open their own IBKR
connection. They drive the always-running FastAPI backend over HTTP (default
`http://localhost:8000`, override with `BACKEND_URL`), so only the backend holds
the single IB session. This avoids the "TWS session connected from a different
IP address" error that occurs when multiple processes open IBKR connections.

Backend positions are each algo's source of truth for what is held.

Shared mechanics live in `algo_common.py`: `BackendClient` (the async HTTP
wrapper for the backend REST API — market data, positions, orders, cancels,
closes), `make_logger` (console + per-run file logs under `backend/algo/logs/`),
the `ema`/`rsi` indicator math, and the `now_ny` US-Eastern clock. Strategy
logic, session gating, and position management stay in each algo file.

All algos price marketable limits off the live bid/ask (`/market/quote`), skip
entries when the spread is too wide to pay for, and follow a cancel-then-place
convention for protective stops (never two live SELL stops on one position).

- `top_trade_rate_algo.py` — polls the TOP_TRADE_RATE scanner, ranks candidates
  (activity + trend/VWAP), opens guarded longs. Risk design per the published
  "stocks in play" research (Zarattini/Barbon/Aziz): vol-scaled stop width
  (1.5×30-min vol, clamped 0.8–2.5%), risk-based sizing ($12/stop distance,
  ≤$1.5k). Mini-profit ladder: at +0.5×stop sell half at the bid + breakeven
  the rest; at +1×stop trail the runner (stop-width tiers). Stall time-stop
  45 min; cooldown 30 min after losers, 10 min after winners. RTH only.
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

Run (backend must be up):

```bash
python backend/algo/top_trade_rate_algo.py
python backend/algo/soxl_soxs_momentum_algo.py
python backend/algo/opening_range_breakout_algo.py
python backend/algo/vwap_reversion_algo.py
python backend/algo/news_sentiment_algo.py
```
