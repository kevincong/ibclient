# IBKR Trading Platform - Frontend

React-based frontend for the IBKR algorithmic trading platform.

## Features

- **TradingView Charts**: Real-time stock charts with TradingView widget integration
- **Order Entry**: Place market, limit, stop, and trailing stop orders
- **Position Management**: View current positions and P&L
- **One-Click Exit**: Close individual positions or all positions at once

## Tech Stack

- React 19
- Vite (build tool)
- Native Fetch API for HTTP requests
- TradingView Widget Library

## Prerequisites

- Node.js (v16 or higher)
- Running FastAPI backend on `http://localhost:8000`

## Installation

```bash
# Install dependencies
npm install
```

## Development

```bash
# Start development server (default: http://localhost:5173)
npm run dev
```

The development server will start with hot module replacement (HMR) enabled.

## Build for Production

```bash
# Build optimized production bundle
npm run build

# Preview production build
npm run preview
```

## Project Structure

```
frontend/
├── src/
│   ├── components/
│   │   ├── TradingViewWidget.jsx    # TradingView chart component
│   │   ├── SymbolCard.jsx           # Per-symbol card with chart & controls
│   │   ├── SymbolCard.css
│   │   ├── AccountInfo.jsx          # Account summary display
│   │   ├── AccountInfo.css
│   │   ├── OrderForm.jsx            # Order entry form
│   │   ├── OrderForm.css
│   │   ├── PositionsPanel.jsx       # Positions display & management
│   │   └── PositionsPanel.css
│   ├── App.jsx                       # Main application component
│   ├── App.css
│   ├── index.css                     # Global styles
│   └── main.jsx                      # Application entry point
├── public/
├── index.html
└── package.json
```

## Usage

1. Start the backend server first (see backend README)
2. Start the frontend development server: `npm run dev`
3. Open http://localhost:5173 in your browser
4. Enter a stock symbol to view its chart
5. Use the order form to place trades
6. Monitor positions in the positions panel

## API Integration

The frontend connects to the FastAPI backend at `http://localhost:8000` with the following endpoints:

- `GET /account/profile` - Account summary
- `GET /account/portfolio` - Portfolio positions
- `POST /orders/market` - Place market order
- `POST /orders/limit` - Place limit order
- `POST /orders/stop` - Place stop order
- `POST /orders/trailing-stop` - Place trailing stop order
- `GET /positions/` - Get all positions
- `POST /positions/close/{symbol}` - Close specific position
- `POST /positions/close-all` - Close all positions
- `GET /watchlist/` - List all watchlists
- `GET /watchlist/{name}` - Get specific watchlist

## Configuration

To change the backend API URL, update the `API_BASE_URL` constant in:
- `src/components/OrderForm.jsx`
- `src/components/PositionsPanel.jsx`
