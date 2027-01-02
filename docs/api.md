# API

Every response is `{"success": true, "data": ...}`; errors are `{"success": false, "detail": ...}` with the status from the typed error (400 bad request, 404 not found, 422 validation, 503 not connected / no market data, 504 IB timeout, 500 otherwise). Interactive documentation is served at `http://localhost:8000/docs` while the backend runs. Back to the [README](../README.md).

| Method | Path | What it does |
|--------|------|--------------|
| GET  | `/health` | Connection, mode, client id, session, `market_data` (live / blocked), `ib_runtime` (ib_async's counts since the connect: requests by outcome, throttling, streams held, IB error codes) |
| GET  | `/account/profile`, `/account/portfolio`, `/account/pnl` | Account summary, portfolio, daily/unrealized/realized P&L |
| GET  | `/market/price/{symbol}`, `/market/quote/{symbol}` | Price; bid/ask/last/spread with `data_type` and `live`, and the touch's sizes `bid_size` / `ask_size` (shares) |
| GET  | `/market/history/{symbol}` | Historical bars; without `use_rth`, intraday bars include extended hours and daily or longer bars are the regular session's (`close` = the 16:00 close) |
| GET  | `/market/depth/{symbol}` | Level 2 book (needs a depth subscription), with `age_s` = seconds since IB last changed one of its rows (a frozen feed keeps old rows); `peek=true`: only a book already streaming, never takes a line (404 otherwise), with exchange per level, spread, imbalance, microprice |
| GET  | `/market/depth/active` | the books streaming now (IBKR allows 3), who reads each, and `changed_s` (seconds since the book last changed) |
| GET  | `/market/ticks/{symbol}?since=` | Tick-by-tick quotes and trades after sequence `since`; the first call starts the stream (2 symbols at most, 60 s linger) |
| GET  | `/market/flow/{symbol}` | Buy- vs sell-initiated volume (Lee-Ready) |
| GET  | `/market/rvol/{symbol}` | Time-of-day relative volume |
| GET  | `/fundamentals/{symbol}?as_of=&quarters=` | What the company had reported to the SEC before a day (default today): latest quarter, year ago, four quarters, balance sheet, growth |
| GET  | `/short-interest/{symbol}?as_of=&periods=` | Shares sold short at FINRA's last counts (twice a month), days to cover, change |
| GET  | `/earnings/{symbol}?as_of=` | When the company is expected to report next, and in which part of the day |
| GET  | `/earnings/?days=7` | Who is expected to report in the next days |
| GET  | `/fundamentals/` | How fresh the table of company figures is, and how many companies it holds |
| GET  | `/market/ssr/{symbol}` | SEC Rule 201 short sale restriction state (today, or the next trading day) |
| GET  | `/market/contract/{symbol}` | Stock type, industry, listing |
| POST | `/orders/market`, `/orders/limit`, `/orders/stop`, `/orders/trailing-stop`, `/orders/bracket`, `/orders/quick`, `/orders/on-close` | Place orders (tag with `X-Order-Ref`); on-close = market-on-close, or limit-on-close with `limit_price`, optionally joining a stop's `oca_group` |
| GET  | `/orders/open`, `/orders/executions`, `/orders/{id}` | Working orders, today's fills (with `commission`, `realizedPNL` and `liquidity`: `add` / `remove` / `routed` from IB's `lastLiquidity`, null when IB sent none; `arrivalBid` / `arrivalAsk` / `arrivalAgeS`: the quote streaming when this backend sent the order, stock market / limit orders only, null when unknown; on a stock stop fill `stopOrderType` / `stopPrice` / `stopBid` / `stopAsk` / `stopQuoteAgeS`: the stop's type and level at the fill (a trail's ratcheted `trailStopPrice`) and the quote streaming then, null otherwise), one order (with its arrival quote) |
| POST | `/orders/cancel/{id}`, `/orders/cancel-all` | Cancel one / kill switch |
| GET  | `/positions/` | Positions |
| POST | `/positions/close/{symbol}`, `/positions/close-all` | Close (session-aware, whole shares); a close with `{"shares": 10}` (signed: + long, - short) closes at most those and, when the account holds more, cancels only the orders with the caller's `X-Order-Ref`; a close is a 503 / 504 when TWS's open-order list can't be read, nothing sent, and a 400 when IB ends the order unfilled within 2 s of it being sent (a rejection: the position is still held and its stops were cancelled for the close); close-all waits for that once, after its last close (such a row is `Error`), reads the open-order list again before each position, and once a read fails closes the positions the last list read shows no other client's order on (rows with `warning`) and refuses the rest (`status: Refused`); it re-reads the positions after each pass (up to 3) for ones opened meanwhile and reports what is left as `status: Residual`; if any row is `Error`, `Refused` or `Residual` the answer is a 200 with `success: false`, a `detail` naming them and every row in `data` |
| GET  | `/options/strategies`, `/options/chain/{symbol}` (`?expiry=`), `/options/quotes/{symbol}` | Strategy catalog + playbook, expirations/strikes (one expiration's own with `expiry`), quotes with IV and greeks |
| GET  | `/options/regime/{symbol}`, `/options/recommend/{symbol}` | Trend/volatility regime and the strategy it calls for (built and priced) |
| POST | `/options/strategy/preview`, `/options/strategy` | Build (`auto` or a named strategy, optional `max_risk` sizing) / place it as one combo order |
| POST | `/options/order/preview`, `/options/order` | Price / place explicit legs, incl. closes and rolls (signed limit: + debit, - credit) |
| GET  | `/options/positions` | Option positions with strike, right, expiry, DTE |
| GET  | `/futures/markets` | The futures markets the platform knows (`app/core/market/futures.py`): IB symbol and trading class, sector, delivery, months held, roll rule, full-size proxy |
| GET  | `/futures/chain/{root}` (`?expired=true`), `/futures/active/{root}` | A market's live contracts from IB (each held month with its roll day; `expired`: also those IB still lists after expiry, ~2 years) / the contract to hold today, its roll day and the next one |
| GET  | `/futures/history/{con_id}` (`?bar_size=1 day&duration=1 Y&use_rth=false&end=`, `end` = ISO date / datetime, New York time), `/futures/quote/{con_id}` | One contract's bars / its quote (not live without the account's CME real-time data, IB error 354) |
| GET  | `/futures/positions` | Futures positions (read only: no futures orders yet) |
| POST | `/options/positions/close/{conId}` | Close one option position with a limit order (400 while a working combo order includes the leg) |
| GET  | `/news/providers`, `/news/headlines/{symbol}`, `/news/article/{provider}/{id}` | News |
| GET  | `/news/decisions?limit=` | What the news algo did about each results story (`bought` / `skipped` / `missed` / `old` / `unfilled`, with why); `news` is the story's `time` in the feed |
| GET  | `/news/feed?since=&symbols=&limit=` | New news from every source (IB's headlines, SEC filings) in the order it arrived, with FinBERT's score, `kind` and `importance` (`high` / `medium` / `low`); asking for `symbols` keeps their headlines collected. A headline is held up to 10 s for its score; pass the returned `seq` as the next `since`; `dropped` = older items `limit` cut. Sources' state: `/health` `news_feed` |
| GET  | `/news/share-sales/{symbol}?since=` | The company's SEC filings accepted after `since` (ISO, New York time) by which it sells shares or registers them for sale: `filings` of `form` (424B1/4/5/7, S-1, S-3, F-1, F-3 and amendments; an 8-K about an unregistered sale) and `time`, newest first. 404 = not on the SEC's list or too many filings to read back; 503 without `SEC_USER_AGENT` |
| POST | `/news/tone` | FinBERT's score of up to 64 headlines, -1 bad .. +1 good (503 without `requirements-news.txt`) |
| POST | `/news/second-look` | Claude's buy / skip on a headline FinBERT doubts (paper accounts only; `NEWS_CLAUDE_USD` a day) |
| GET  | `/watchlist/`, `/watchlist/{name}`, `/watchlist/most-active`, `/watchlist/top-trade-rate` | Watchlists and scanners |
| GET  | `/algos/`, `/algos/{key}/log` | Algo status, owned symbols, log tail |
| GET  | `/agents/decisions?day=` | What the trading agents read that day, what they decided and why, what it cost, how their forecasts ended |
| POST | `/algos/{key}/start`, `/algos/{key}/stop?flatten=` | Start (optional `sessions`) / stop / stop & flatten |
| GET  | `/positions/hedge/{symbol}?quantity=` | Protective stop (2 x ATR) and a VOO / IYW market hedge sized by beta, with commissions |
| GET  | `/watchlist/scan/{scan_code}`, `/watchlist/scan-codes` | Any of IB's stock scanners (`HIGH_OPEN_GAP`, `HOT_BY_VOLUME`, ...) with filters; the list of codes |
| POST | `/watchlist/reload` | Reload the watchlists from `config.json` |
| GET  | `/allocator/`, `/allocator/size/{key}` | The allocator's settings, the market's state and each algo's size today; one algo's size (recorded as given) |
| POST | `/allocator/settings` | Replace its settings |
| GET  | `/backtests/`, `/backtests/{run_id}`, `/backtests/bars/{symbol}`, `/backtests/scorecard`, `/backtests/calendar` | Backtest runs and their results, the bars behind a trade, the paper scorecard, each saved day's net result |
| POST | `/backtests/run`, `/backtests/{run_id}/stop` | Launch / stop a backtest or sweep (detached process) |
| DELETE | `/backtests/{run_id}` | Delete a run's folder |

Full interactive documentation at `/docs` when running.
