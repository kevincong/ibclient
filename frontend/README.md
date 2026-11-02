# IBKR Desk - Frontend

Single-page trading desk for the IBKR algorithmic trading platform: account
health, a scanner-driven watchlist, charting, order entry with risk sizing,
positions with stop-protection status, orders/fills, and a monitor for the
standalone algos.

## Features

- **Top bar**: paper/LIVE mode, TWS / IB-server / live-data status (a red
  banner when another login on the same IBKR username, such as the mobile
  app, blocks live quotes and/or historical data; the order ticket then tags
  quotes DELAYED / FROZEN), current US
  market session with the New York clock, theme toggle, and the two kill
  switches (cancel all orders, flatten all), both behind a confirmation.
- **KPI strip**: net liquidation, day / unrealized / realized P&L, gross
  exposure and leverage, open risk to stops (with an unprotected-position
  count), buying power, margin cushion, fills and fees today.
- **Watchlist**: holdings first, then the Top Trade Rate scanner in rank
  order, plus a lookup for any symbol. A bot icon marks symbols an algo owns
  (from the algos' ownership ledgers).
- **Chart**: one TradingView chart (1-min, VWAP + volume) for the selected
  symbol, following the app theme.
- **Order ticket**: live bid/ask/spread (flags spreads wider than the algos'
  0.40% gate; click a side to use it as the price), market / limit / bracket /
  stop / trailing-stop orders, TIF and extended hours. Brackets have
  risk-based sizing (risk $ / stop distance, like the algos), risk as % of
  net liq, and reward:risk. **Protect** pre-fills a GTC stop for the held
  position. Quick buy/sell uses the backend's preset dollar amount. On a LIVE
  account every order asks for confirmation. Every dashboard order is tagged
  `manual:dashboard` (IB orderRef), so the algos never adopt it.
- **Positions**: per position the algo that owns it (from its ownership
  ledger) or "Manual", P&L $ and %, weight of net liq, and protection: the working exit
  stop/trail, its level and distance, or a red **None**. A banner lists
  unprotected positions.
- **Exposure**: long / short / net exposure and a diverging bar per symbol.
- **Orders**: working orders (bracket children marked, cancel per order) and
  today's fills with commission and realized P&L; each shows its source
  (`algo · <key>`, `manual · dashboard/mcp`, or `untagged` for orders placed
  before tagging or outside this platform).
- **Algos**: every algo in `backend/algo/`, whether it's running, whether the
  current session is one it trades, and its latest run's orders / fills /
  exits / errors and logged P&L. **Log** opens a live tail filtered to trades &
  risk, all lines, or errors. **Start** launches a stopped algo (for top trade
  rate the dialog picks the sessions it trades: RTH / pre & after-hours /
  overnight; the card's session chips show what's on); a running one
  has **Stop** (positions keep their broker stops) and **Stop & flatten** (the
  algo closes only its own positions first), each behind a confirmation that
  names the PAPER/LIVE account. The card shows "Stopping…" / "Flattening…"
  until that process exits.

## Tech Stack

- React 19 + Vite
- Tailwind CSS v4 (theme tokens in `src/index.css`, dark default + light)
- TanStack Query for polling, caching, and mutations
- lucide-react icons
- TradingView widget library

## Development

```bash
npm install
npm run dev     # http://localhost:5173 (backend must be up on :8000)
npm run lint
npm run build
```

Set `VITE_API_BASE_URL` to point at a different backend (default
`http://localhost:8000`).

## Project Structure

```
src/
├── App.jsx                  # Layout; derives shared stats from one data snapshot
├── main.jsx                 # QueryClient + toast providers
├── index.css                # Tailwind import + semantic color tokens (dark/light)
├── lib/
│   ├── api.js               # fetch wrapper that unwraps {success, data | detail}
│   ├── hooks.js             # polled queries + trade mutations
│   ├── insights.js          # account totals (base currency), stop protection, algo ownership
│   ├── format.js            # money / pct / price formatting
│   └── toast.js             # toast context hook
└── components/
    ├── TopBar.jsx  KpiStrip.jsx  Watchlist.jsx  TradingViewWidget.jsx
    ├── OrderTicket.jsx  PositionsTable.jsx  ExposureChart.jsx
    ├── OrdersPanel.jsx  AlgosPanel.jsx
    ├── Toast.jsx            # toast provider
    └── ui.jsx               # Card, Badge, Button, Segmented, Field, ConfirmDialog…
```

## Backend endpoints used

`/health`, `/account/profile`, `/account/pnl`, `/positions/`,
`/positions/close/{symbol}`, `/positions/close-all`, `/orders/open`,
`/orders/executions`, `/orders/{market,limit,stop,trailing-stop,bracket,quick}`,
`/orders/cancel/{id}`, `/orders/cancel-all`, `/market/quote/{symbol}`,
`/watchlist/top-trade-rate`, `/algos/`, `/algos/{key}/log`,
`/algos/{key}/start`, `/algos/{key}/stop`. Non-GET requests send
`X-Order-Ref: manual:dashboard`.

Requires Node 20.19+ or 22.12+ (Vite 8).
