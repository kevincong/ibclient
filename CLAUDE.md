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
  ├── app/           # FastAPI application code
  ├── algo/          # Standalone trading algos (HTTP clients of the backend)
  ├── main.py        # FastAPI entry point
  ├── mcp_server.py  # MCP server for Claude Code
  └── config.json    # IBKR connection settings
frontend/            # React + Vite frontend
start.sh             # Start/stop all services
.env                 # Environment variables (credentials)
```

## Development Commands

```bash
# Install dependencies
pip install -r requirements.txt

# Run FastAPI development server
fastapi dev backend/main.py

# Start/stop all services (backend, frontend, MCP server)
./start.sh start
./start.sh stop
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
- Market data: current price (`GET /market/price/{symbol}`) and historical bars
  (`GET /market/history/{symbol}`). Price falls back to the latest historical bar
  close when no live/delayed snapshot is available (e.g. outside RTH)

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

- `top_trade_rate_algo.py` — polls the TOP_TRADE_RATE scanner, ranks candidates
  (activity + trend/VWAP), opens guarded longs, and graduates them to a trailing
  stop after a profit cushion. RTH only.
- `soxl_soxs_momentum_algo.py` — momentum regime switch on the SOXL/SOXS pair
  (one side at a time or flat) across RTH, extended, and overnight sessions.
  Outside RTH it uses session-configured marketable limit orders (overnight
  routes to the `OVERNIGHT` venue and requires overnight trading permission).

Run (backend must be up):

```bash
python backend/algo/top_trade_rate_algo.py
python backend/algo/soxl_soxs_momentum_algo.py
```
