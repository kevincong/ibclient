# IBKR Desk - Frontend

Single-page trading desk for the IBKR algorithmic trading platform: account
health, a scanner-driven watchlist, charting, order entry with risk sizing,
positions with stop-protection status, orders/fills, and a monitor for the
standalone algos.

## Features

- **Top bar**: paper/LIVE mode, TWS / IB-server / live-data status, an "IB requests" dot
  (`/health` `ib_runtime`: amber while ib_async throttles or once a request timed out, was
  refused or failed this session; the counts and IB's error / warning codes in its tooltip) (a red
  banner when another login on the same IBKR username, such as the mobile
  app, blocks live quotes and/or historical data; the order ticket then tags
  quotes DELAYED / FROZEN; another red banner while `/health` `portfolio` reports held
  positions without portfolio rows for 10 s or more: positions reads are refused until they arrive), current US
  market session with the New York clock, theme toggle, and the two kill
  switches (cancel all orders, flatten all), both behind a confirmation.
- **KPI strip**: net liquidation, day / unrealized / realized P&L, gross
  exposure and leverage, open risk to stops (with an unprotected-position
  count), buying power, margin cushion, fills and fees today.
- **Watchlist**: holdings first, then a scan in rank order, plus a lookup
  for any symbol. The scan is picked from a list (`src/lib/scans.js`,
  remembered per browser): Top trade rate (default), Stocks in play (5-minute
  volume vs the name's average, ORB's scan universe), Hot by volume, Gap up,
  Gap down and Halted. All but top trade rate use the Scan Recorder's filters
  (price > $5, average volume > 1M, market cap > $1B), so they are the lists
  the algos are backtested on. A bot icon marks symbols an algo owns
  (from the algos' ownership ledgers).
- **Order book**: Level 2 for the books the backend already streams (IBKR
  allows 3 at once and top trade rate, order flow and the Book Recorder hold
  them), so it never asks IB for one: a tab per book (clicking one also
  makes it the selected symbol, so the chart above shows it), a 10-level ladder with
  each level's exchange and size bars, spread / mid / microprice, the
  depth-weighted imbalance gauge with top trade rate's entry thresholds, and
  who reads the book. Polls `/market/depth/active` and `?peek=true` only
  while the card is open.
- **Chart**: live candles for the selected symbol from the backend's own IBKR
  bars (`LiveChart.jsx`, TradingView's open-source Lightweight Charts): no
  exchange delay. `GET /market/history` is reloaded every 20 s and the live
  quote moves the last candle in between. Volume, session VWAP on intraday
  intervals (1m / 5m / 15m / 1h / 1D, extended hours included), New York
  time, and a dashed line at the open position's average cost. A switch in
  the card header brings back the TradingView widget (drawing tools and
  studies, but exchange-delayed data); the choice is remembered.
- **Order ticket**: live bid/ask/spread (flags spreads wider than the algos'
  0.40% gate; click a side to use it as the price), market / limit / bracket /
  stop / trailing-stop orders, TIF and extended hours. Brackets have
  risk-based sizing (risk $ / stop distance, like the algos), risk as % of
  net liq, and reward:risk. **Protect** pre-fills a GTC stop for the held
  position. Quick buy/sell uses the backend's preset dollar amount. On a LIVE
  account every order asks for confirmation. Every dashboard order is tagged
  `manual:dashboard` (IB orderRef), so the algos never adopt it.
- **Protect** card: appears only while a manual stock position has nothing
  protecting it (no stop for all its shares, no long put / call on it, no
  market hedge). For the uncovered shares it shows three priced choices: a
  stop 2 x ATR(14) away (recommended: caps the loss), options for 100+
  shares (a protective put or collar on a long, a protective call on a short;
  one contract per 100 shares, the rest flagged for a stop), and a market hedge in VOO / QQQM
  sized by beta, with how much of the daily variance it removes (often
  little for one stock: the loss isn't capped). Each opens a confirmation
  with the exact order. Market hedges use VOO / QQQM because the algos trade
  SPY / QQQ and IB nets shares.
- **Options** (for the selected symbol):
  - *Strategy*: the underlying's regime (trend, premium cheap / fair / rich
    with its volatility rank, squeeze, ADX / IV / HV) and the strategy it
    calls for, with alternatives and what to do if you hold the shares. Pick
    `Auto` or any catalog strategy, size by contracts or by a max-loss
    budget, optionally set days to expiry, then **Build & price**.
  - *Chain*: one expiration's calls and puts around the money (bid / ask /
    delta, refreshed every 15 s). Click an ask to buy or a bid to sell, up
    to 4 legs, then **Price legs** (also how to close or roll a spread in one
    order).
  - Both produce the same preview, priced by the backend: legs, max profit /
    max loss, breakevens, chance of profit, position greeks, warnings (wide
    markets, quotes not live, estimated greeks, near expiry, too few shares)
    and a payoff diagram at the front expiry (hover or arrow keys read the
    P/L at a price). The order box prices at the mid or natural, or at your
    own net limit, and always asks for confirmation; it sends exactly the
    previewed legs as one order (a combo for 2+ legs).
  - *Positions*: option positions across all symbols with expiry, days
    left, mark and P&L; **Close** sells / buys back one contract line at the
    touch.
- **Positions**: stock positions only (options have their own tab, so an
  option is never shown, stop-checked or closed as its underlying). Per
  position the algo that owns it (from its ownership
  ledger) or "Manual", P&L $ and %, weight of net liq, and protection: the working exit
  stop/trail, its level and distance, or a red **None**. A banner lists
  unprotected positions.
- **Exposure**: long / short / net exposure and a diverging bar per symbol.
- **Orders**: working orders (bracket children marked, cancel per order) and
  today's fills with commission and realized P&L; each shows its source
  (`algo · <key>`, `manual · dashboard/mcp`, or `untagged` for orders placed
  before tagging or outside this platform). Option orders and fills show
  their strike / right / expiry; combos show their leg count and a net limit
  marked `cr` (credit) or `db` (debit).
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
  The data recorders and tools (book, quote and scan recorders, Discord
  notifier: no orders) are not cards but a **Data recorders** list below them: running or stopped, their
  own status line, when they last wrote, and Start / Stop / Log. A recorder
  quiet for longer than its limit in a session it should record turns amber
  ("Not recording"), and a stopped one shows red in those sessions: a missed
  recording can't be made up later.
- **Agent decisions**: shown once the trading agent has decided something. For the picked day each filing it
  read, the latest first: the decision (passed, opened, closed ...), its forecast, the reason in the model's
  words (click it for all of it and the first look), the order or why it was refused, and what it cost. A
  forecast whose last day is over also shows what the stock did next to SPY. Routine filings are under *All*.
- **Paper scorecard**: every algo's real paper trades after commissions, from
  the fills `python -m backtest scorecard` saves after each close (IB keeps only
  today's): the picked day's trades and net, all trades, net and fees so far,
  net per trade against the expectation the algo was given before its paper
  run, open lots, and the forward-test checks (in range / outside / wait;
  hover a badge for its numbers). A line below the table says how TWS's figure for
  the day (the account's currency, open positions included) fits the total.
- **Backtests**: every result folder of the backtester
  (`backend/backtest/results/`, whether started here or with `python -m
  backtest`), newest first. **New backtest** (or the flask button on an algo
  card) picks the algo, a date range within the saved bars, overrides
  (`NAME=value`, `sim.NAME=value`, `env.NAME=value`, one per line) and, for a
  sweep, grid lines (`NAME=v1,v2`). The form lists what the run can't tell
  you for that algo: whether the bars are regular hours only or include
  extended hours, that no backtest covers the overnight session, that
  book-driven entries depend on `sim.edge`, and that simulated spreads are
  calibrated on regular-hours books. One runs at a time, with its console
  output shown live and a **Stop**. A finished run shows net P&L, trades, win
  rate, profit factor, average trade, max drawdown, best / worst day and
  Sharpe; the cumulative P&L curve by trade (hover or arrow keys read a
  trade, click selects it); net P&L per day; P&L by symbol, by the order
  type that closed the trade and by side; and the trades table (sortable).
  The selected trade is drawn on the real 1-minute bars it was simulated on,
  with entry and exit marked and the holding period shaded. A sweep is a
  ranked, sortable table of its combinations. **Tweak & rerun** reopens the
  form with a run's settings; the trash button deletes its folder.

## Tech Stack

- React 19 + Vite
- Tailwind CSS v4 (theme tokens in `src/index.css`, dark default + light)
- TanStack Query for polling, caching, and mutations
- lucide-react icons
- Lightweight Charts (live chart) and the TradingView widget library

## Development

```bash
npm install
npm run dev     # http://localhost:5173 (backend must be up on :8000)
npm run lint
npm run build
npm run e2e:mock  # Playwright against a simulated backend: every button and error case (as CI)
npm run shots     # retake the README's banner and pictures (docs/images) from the dashboard on a made-up day (shots/)
npm run e2e     # Playwright against the running dashboard + backend, in your installed Chrome
```

`npm run e2e:mock` (`e2e-mock/`) needs no backend and sends nothing anywhere: the browser answers the
page's `/api` calls itself (`backend.js`). `actions.spec.js` clicks every button that changes something
and compares the request with `requests.json`; `problems.spec.js` covers refused orders, a backend, TWS
or feed that is down, delayed quotes and input the ticket must refuse. `reads.spec.js`: a read that
fails shows as unknown, never as "no positions", "no orders" or "no stop". `refused.spec.js` refuses every
route the page uses once: an action says why and not that it went through, a read says why or shows a
dash. `choices.spec.js`: what a choice (time in force, hours, size, price, legs) changes in the request
that follows it. `clicks.spec.js` clicks every control with an order ready in the ticket: only the few it
names may send something by a click alone. A call the simulated backend doesn't know fails the test.
`backend/tests/test_dashboard_requests.py` checks the same `requests.json` against the real routes and
their models, and fails when a route is neither in `refused.spec.js` nor named there with who uses it, so
none is forgotten. The simulated answers are written by hand: a change in what
the real API returns shows in `npm run e2e`, not here.

`npm run e2e` (`e2e/dashboard.spec.js`) is read-only: it fails on console errors, failed backend
calls or any request that changes something, and walks every card (scans, chart intervals, option
preview, algo log, scorecard, backtests). `E2E_ORDERS=1` adds one far paper limit placed from the
ticket and cancelled from its row (refused unless paper + DU, RTH, and the symbol is nobody's).
Not in CI: it needs TWS. Part of the [full platform check](../docs/full-check.md).

The page calls the backend at `/api` on its own origin: the dev server forwards it to
`http://127.0.0.1:8000` (`vite.config.js`; `API_PROXY_TARGET` changes the target), so the
dashboard works from any address that reaches the dev server, e.g. a phone over Tailscale
([docs/setup.md](../docs/setup.md#the-dashboard-on-your-phone-tailscale-optional)). Set
`VITE_API_BASE_URL` only to call a backend directly (its CORS must allow the page's origin).

## Project Structure

```
src/
├── App.jsx                  # Layout; derives shared stats from one data snapshot
├── main.jsx                 # QueryClient + toast providers
├── index.css                # Tailwind import + semantic color tokens (dark/light)
├── lib/
│   ├── api.js               # fetch wrapper that unwraps {success, data | detail}
│   ├── hooks.js             # polled queries + trade mutations
│   ├── insights.js          # account totals (base currency), stock vs option holdings,
│   │                        #   stop protection, algo ownership
│   ├── format.js            # money / pct / price / option-contract formatting
│   ├── chart.js             # axis ticks, measured width, New York date / time labels
│   ├── scans.js             # the scanner picker's scan list and their filters
│   └── toast.js             # toast context hook
└── components/
    ├── TopBar.jsx  KpiStrip.jsx  Watchlist.jsx  LiveChart.jsx  TradingViewWidget.jsx
    ├── OrderTicket.jsx  PositionsTable.jsx  ExposureChart.jsx
    ├── OrdersPanel.jsx  AlgosPanel.jsx
    ├── ProtectCard.jsx      # protect an unprotected manual position (stop, option, or market hedge)
    ├── ScorecardCard.jsx    # paper scorecard: real algo trades after fees vs their expectation
    ├── OptionsPanel.jsx     # regime, strategy builder, chain legs, preview + order, positions
    ├── OrderBookCard.jsx    # Level 2 of the books already streaming (peek: never takes a depth line)
    ├── PayoffChart.jsx      # P/L-at-expiry diagram (SVG, hover + keyboard read-out)
    ├── BacktestPanel.jsx    # backtest list, run / sweep form, stats, breakdowns, trades
    ├── BacktestCharts.jsx   # equity curve, daily P&L bars, a trade on its bars (SVG)
    ├── Toast.jsx            # toast provider
    └── ui.jsx               # Card, Badge, Button, Segmented, Field, ConfirmDialog…
```

## Backend endpoints used

`/health`, `/account/profile`, `/account/pnl`, `/positions/`,
`/positions/close/{symbol}`, `/positions/close-all`, `/orders/open`,
`/orders/executions`, `/orders/{market,limit,stop,trailing-stop,bracket,quick}`,
`/orders/cancel/{id}`, `/orders/cancel-all`, `/market/quote/{symbol}`,
`/watchlist/top-trade-rate`, `/watchlist/scan/{code}`, `/algos/`, `/algos/{key}/log`,
`/algos/{key}/start`, `/algos/{key}/stop`, `/backtests/`, `/backtests/{id}`,
`/backtests/bars/{symbol}`, `/backtests/run`, `/backtests/{id}/stop`,
`DELETE /backtests/{id}`, and for options
`/options/strategies`, `/options/regime/{symbol}`, `/options/chain/{symbol}`,
`/options/quotes/{symbol}`, `/options/strategy/preview`,
`/options/order/preview`, `/options/order`,
`/options/positions/close/{conId}`. Non-GET requests send
`X-Order-Ref: manual:dashboard`.

Requires Node 22.12+ (Vite 8; Node 20 is end of life); CI builds on 22, 24 and 26. `npm` refuses an older Node through the `engines` field.
