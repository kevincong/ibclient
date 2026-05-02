# Interactive Brokers Trading Platform

Full-stack algorithmic trading platform for Interactive Brokers with FastAPI backend and React frontend.

## Features

### Backend (FastAPI)
- REST API for IBKR trading operations
- Account profile and portfolio information
- Order placement (market, limit, stop, trailing stop)
- Position management with bulk exit functionality

### Frontend (React)
- TradingView widget integration for real-time charts
- Interactive order entry form
- Real-time position monitoring
- One-click close all positions

## Prerequisites

- Python 3.10+
- Node.js 16+ (for frontend)
- Interactive Brokers account (paper or live)
- TWS (Trader Workstation) or IB Gateway running locally

## Quick Start

### 1. Clone and Install Dependencies

```bash
git clone <repository-url>
cd ibclient
pip install -r requirements.txt
```

### 2. Configure IBKR Connection

Edit `backend/config.json` with your TWS/Gateway connection details:
- Paper trading: port 7497 (default)
- Live trading: port 7496

### 3. Set Up Environment Variables

```bash
cp .env.example .env
```

Edit `.env` with your IBKR credentials (optional, depending on your setup).

### 4. Start TWS or IB Gateway

Make sure TWS or IB Gateway is running and API connections are enabled:
- In TWS: File → Global Configuration → API → Settings
- Enable "Enable ActiveX and Socket Clients"
- Note the Socket port (7497 for paper, 7496 for live)

### 5. Run the Backend

```bash
fastapi dev backend/main.py
```

The API will be available at `http://localhost:8000`

API documentation: `http://localhost:8000/docs`

### 6. Run the Frontend (Optional)

```bash
cd frontend
npm install
npm run dev
```

The frontend will be available at `http://localhost:5173`

## Docker

### Build the Image

```bash
docker build -t ibkr-api .
```

### Run with Docker

```bash
docker run -d \
  --name ibkr-api \
  --network host \
  -v $(pwd)/backend/config.json:/app/backend/config.json \
  -v $(pwd)/.env:/app/.env \
  ibkr-api
```

Note: `--network host` is used to connect to TWS/Gateway running on localhost.

## API Endpoints

### Account
- `GET /account/profile` - Get account information
- `GET /account/portfolio` - Get portfolio positions

### Orders
- `POST /orders/market` - Place market order
- `POST /orders/limit` - Place limit order
- `POST /orders/stop` - Place stop order
- `POST /orders/trailing-stop` - Place trailing stop order

### Positions
- `GET /positions/` - Get current positions
- `POST /positions/close/{symbol}` - Close specific position
- `POST /positions/close-all` - Close all positions

### Watchlist
- `GET /watchlist/` - List all watchlists
- `GET /watchlist/{name}` - Get specific watchlist
- `POST /watchlist/reload` - Reload watchlists from IBKR

Full API documentation available at `/docs` when running.

## Project Structure

```
backend/
  ├── app/
  │   ├── api/              # API route handlers
  │   │   ├── account.py
  │   │   ├── orders.py
  │   │   ├── positions.py
  │   │   └── watchlist.py
  │   ├── core/             # Core functionality
  │   │   └── ib_connection.py
  │   ├── models/           # Pydantic models
  │   └── services/         # Business logic
  ├── main.py               # FastAPI application entry point
  ├── mcp_server.py         # MCP server for Claude Code integration
  └── config.json           # IBKR connection configuration
frontend/
  ├── src/
  │   ├── components/       # React components
  │   │   ├── TradingViewWidget.jsx
  │   │   ├── SymbolCard.jsx
  │   │   ├── AccountInfo.jsx
  │   │   ├── OrderForm.jsx
  │   │   └── PositionsPanel.jsx
  │   ├── App.jsx           # Main application
  │   └── main.jsx          # Entry point
  └── package.json          # Node dependencies
start.sh                    # Start/stop all services
requirements.txt            # Python dependencies
.env                        # Environment variables
```

## Development

### Start All Services

```bash
./start.sh start    # Start backend, frontend, and MCP server
./start.sh stop     # Stop all services
./start.sh restart  # Restart all services
```

### Running Individually

```bash
fastapi dev backend/main.py
```

This enables auto-reload on code changes.

### Testing the API

Use the interactive API docs at `http://localhost:8000/docs` or curl:

```bash
# Health check
curl http://localhost:8000/health

# Get account profile
curl http://localhost:8000/account/profile

# Place a market order
curl -X POST http://localhost:8000/orders/market \
  -H "Content-Type: application/json" \
  -d '{"symbol": "AAPL", "action": "BUY", "quantity": 10}'
```

## Configuration

### backend/config.json

```json
{
  "paper_trading": {
    "host": "127.0.0.1",
    "port": 7497,
    "client_id": 1
  },
  "live_trading": {
    "host": "127.0.0.1",
    "port": 7496,
    "client_id": 2
  },
  "default_mode": "paper_trading"
}
```

## Troubleshooting

### Connection Refused

- Ensure TWS or IB Gateway is running
- Verify API connections are enabled in TWS settings
- Check the port number in `config.json` matches TWS
- Verify `client_id` is unique if running multiple connections

### Permission Denied

- Check that your IBKR account has API trading permissions
- For paper trading, ensure you're logged into paper trading account

## License

MIT
