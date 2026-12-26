# Interactive Brokers MCP server for Claude

Lets Claude look at an Interactive Brokers (IBKR) account and trade it: prices, positions, profit and loss, stock
orders with their stops, and options strategies as one order. It runs on your own computer and talks to TWS or IB
Gateway, where you are logged in yourself, so it never sees your IBKR password.

It is part of [ibclient](../README.md), an open-source trading platform in Python with a dashboard, algos and a
backtester. The MCP server doesn't need them: only TWS or IB Gateway has to run.

> [!WARNING]
> It trades the account TWS is logged in to. On a live login its orders are real: start with a **paper** account.
> Research software, no warranty, not financial advice.

## Set it up

1. In TWS or IB Gateway (10.51 or newer), logged in to a paper account, turn on the API:
   [the settings](setup.md#3-tws--ib-gateway-settings).
2. Install the project. It needs Python 3.15:

   ```bash
   git clone https://github.com/kevincong/ibclient.git && cd ibclient
   python3.15 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

3. Tell Claude about it:
   - **Claude Code:** start `claude` in this folder and allow the `ibkr` server. It comes from
     [`.mcp.json`](../.mcp.json), and `/mcp` shows whether it is connected.
   - **Claude desktop app:** Settings → Developer → Edit Config opens `claude_desktop_config.json`. Add the
     server with its full paths, then quit the app and open it again:

     ```json
     {
       "mcpServers": {
         "ibkr": {
           "command": "/path/to/ibclient/.venv/bin/python",
           "args": ["/path/to/ibclient/backend/mcp_server.py"]
         }
       }
     }
     ```

The project ships on TWS's paper port, 7497. IB Gateway listens on another one: change `port` in
[`backend/config.json`](../backend/config.json).

## What Claude can do with it

| | Tools |
|---|---|
| **Look at the account** | `get_account_profile`, `get_portfolio`, `get_positions`, `get_pnl`, `get_executions` (today's fills and what they cost) |
| **See prices** | `get_quote`, `get_stock_price`, `get_top_trade_rate` (the busiest stocks, from IBKR's scanner), `list_watchlists`, `get_watchlist` |
| **Read a company's figures** | `get_fundamentals` (revenue, profit, cash, debt and shares from its reports to the SEC, updated once a day) |
| **Trade stocks and ETFs** | `place_bracket_order` (entry, stop and target together), `place_limit_order`, `place_market_order`, `place_stop_order`, `place_trailing_stop_order`, `place_quick_order` |
| **Watch and undo** | `get_open_orders`, `get_order_status`, `cancel_order`, `cancel_all_orders`, `close_position`, `close_all_positions` |
| **Find an options trade** | `analyze_option_regime` (trend, volatility and the strategies that fit them), `list_option_strategies`, `get_option_chain`, `get_option_quotes`, `preview_option_strategy`, `preview_option_order` (the legs, the price, the most you can lose, the chance of profit) |
| **Trade options** | `place_option_strategy`, `place_option_order`, `get_option_positions`, `close_option_position` |
| **Check the connection** | `get_status` (paper or live? are the prices live?), `connect` |

Ask in plain words:

- "What do I hold, and which positions have no stop?"
- "Buy 20 shares of MSFT at the ask, with a stop 2% below and a target 4% above."
- "Which options strategy fits QQQ right now? Show me one that can't lose more than $300."

## What protects you

- Claude is told to ask you before it places, cancels or closes anything. That is an instruction, not a lock. The
  app asks too before it uses a tool, unless you have allowed that tool or turned those questions off.
- Each tool is marked as one that only reads or one that trades. The app can go by that: let Claude look things up
  without asking, and ask before an order.
- An options order that could lose without limit is refused, unless the order itself says that this is wanted.
- Its orders are marked `manual:mcp`, so the platform's algos leave them alone. Claude sees which stocks an algo
  is trading and is told to warn you.
- What Claude reads here, your balances and positions included, becomes part of your conversation with it.

## From your phone

The Claude phone app can't reach a server on your computer. A Claude Code session there can be
[driven from the phone](setup.md#claude-phone-and-the-research-loop-optional) instead.

## When something doesn't work

Ask Claude for `get_status`: it says whether TWS is connected and, if not, why. After an update of the project,
quit the app and open it again: the server keeps running the old code until then. More in
[Troubleshooting](setup.md#troubleshooting).

Not affiliated with or endorsed by Interactive Brokers.
