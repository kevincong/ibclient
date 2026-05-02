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
- Position management including bulk exit functionality

**Frontend:**
- TradingView widgets for all stocks in IBKR watchlist
- Order entry for long/short positions
- One-click exit all positions
