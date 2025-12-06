Build an IBKR trading platform:
Backend (FastAPI + ib_async):

Stocks/ETFs only, snapshot data (no streaming)
Endpoints:

GET /account/profile - net liq, buying power, cash
GET /account/portfolio - holdings with P&L
GET /positions - open positions
POST /positions/exit-all - close all with market orders
POST /orders - place order (MKT, LMT, STP, TRAIL)
DELETE /orders/{id} - cancel order
GET/POST/DELETE /watchlist - sync with IBKR watchlist


Order params: symbol, action (BUY/SELL), quantity, order_type, limit_price, stop_price, trail_amount, trail_percent

Frontend (React + TypeScript + TailwindCSS):

TradingView advanced-chart widget per watchlist symbol in responsive grid
Order form: long/short, all order types
Positions table with one-click "Exit All" button
Account summary display
Watchlist management (add/remove symbols)

Config: Local only, no auth. IBKR connection via env vars (host, port, client_id).