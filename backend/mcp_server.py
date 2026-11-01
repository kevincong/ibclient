import json
import os
import sys
from contextlib import asynccontextmanager

from mcp.server.mcpserver import MCPServer
from pydantic import TypeAdapter, ValidationError

# Add backend to path so we can import app modules
sys.path.insert(0, os.path.dirname(__file__))

# The MCP server holds its own IB session alongside the backend's; a distinct
# client id keeps TWS from rejecting one of them (error 326, "client id
# already in use"). Override with IB_CLIENT_ID_OFFSET.
os.environ.setdefault("IB_CLIENT_ID_OFFSET", "100")
# Several MCP servers can run at once (each Claude app window / Claude Code
# session starts its own); each takes the first free id of 101-110.
os.environ.setdefault("IB_CLIENT_ID_POOL", "10")

from app.core.ib_connection import ib_connection
from app.core.market_calendar import now_ny, session
from app.core.order_tags import ORDER_REF
from app.models.order_models import (
    BracketOrderRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    QuickOrderRequest,
    StopOrderRequest,
    Symbol,
    TrailingStopOrderRequest,
)
from app.services import data_feed
from app.services.account_service import account_service
from app.services.algo_service import algo_service
from app.services.market_service import market_service
from app.services.order_service import order_service
from app.services.position_service import position_service
from app.services.watchlist_service import watchlist_service

_symbol = TypeAdapter(Symbol)
MCP_ORDER_REF = "manual:mcp"


@asynccontextmanager
async def server_lifespan(server: MCPServer):
    """Connect to IBKR on startup (retrying in the background, like the
    backend), disconnect on shutdown."""
    # stdout is the MCP stdio protocol stream; diagnostics must go to stderr.
    print("MCP Server starting - connecting to IBKR...", file=sys.stderr)
    await ib_connection.start()
    yield
    print("MCP Server shutting down - disconnecting from IBKR...", file=sys.stderr)
    await ib_connection.disconnect()


mcp = MCPServer(
    "IBKR Trading",
    instructions=(
        "You are a trading assistant connected to Interactive Brokers. "
        "You can view account info, manage positions, place orders, and check watchlists. "
        "Always confirm with the user before placing, cancelling or closing orders. "
        "Use get_positions and get_account_profile to understand current state before trading. "
        "Algos may be trading the same account: call get_status before placing or closing an "
        "order, and if an algo owns that symbol tell the user, since closing or adding to it "
        "changes what the algo manages. Orders placed here are tagged manual:mcp and the algos "
        "never adopt manual positions. If get_status shows market data is not live (e.g. the "
        "IBKR mobile app is logged in on the same username), warn that quotes may be delayed."
    ),
    lifespan=server_lifespan,
)


async def _call(fn) -> str:
    """Run a tool body; return JSON, or a readable error the model can act on.
    Inputs are validated with the same models the REST API uses, so symbols
    and actions are normalized ("aapl"/"buy") and bad values are rejected
    before anything reaches IBKR."""
    token = ORDER_REF.set(MCP_ORDER_REF)  # orders from here are manual, not an algo's
    try:
        return json.dumps(await fn(), indent=2, default=str)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'input'}: {err['msg']}" for err in e.errors()
        )
        return f"Error: invalid input: {problems}"
    except Exception as e:
        return f"Error: {e}"
    finally:
        ORDER_REF.reset(token)


# --- Connection Tools ---


@mcp.tool()
async def connect() -> str:
    """Connect or reconnect to IBKR TWS/Gateway."""

    async def run():
        result = await ib_connection.connect()
        if result and result.isConnected():
            return {"status": "connected", "mode": ib_connection.mode}
        return {
            "status": "failed",
            "message": "Could not connect to TWS/Gateway. Make sure it is running.",
        }

    return await _call(run)


@mcp.tool()
async def get_status() -> str:
    """Platform status: IBKR connection (and this server's client id), whether
    market data is live, the US market session, and which algos are running
    and which symbols each one owns. Check before placing or closing orders."""

    async def run():
        await data_feed.probe_if_due()  # this process's own feed check
        now = now_ny()
        algos = algo_service.list_algos()
        owners: dict[str, list[str]] = {}
        for a in algos:
            for sym in a["owned"]:
                owners.setdefault(sym, []).append(a["title"])
        live = ib_connection.market_data_live
        return {
            "connection": {
                "connected": ib_connection.connected,
                "ib_server_connected": ib_connection.connected and ib_connection.server_connected,
                "mode": ib_connection.mode,
                "client_id": ib_connection.client_id,
            },
            "market_data": {
                "live": live,
                "blocked": [] if live else sorted(ib_connection.data_lost_reasons),
            },
            "session": session(now),
            "ny_time": now.isoformat(timespec="seconds"),
            "algos": [
                {
                    "key": a["key"],
                    "title": a["title"],
                    "running": a["running"],
                    "sessions": a["active_sessions"],
                    "owned": a["owned"],
                }
                for a in algos
                if a["running"] or a["owned"]
            ],
            "algo_owned_symbols": owners,
        }

    return await _call(run)


# --- Account Tools ---


@mcp.tool()
async def get_account_profile() -> str:
    """Get account summary: net liquidation, cash, buying power, gross position value, margin."""
    return await _call(account_service.get_account_summary)


@mcp.tool()
async def get_portfolio() -> str:
    """Get full portfolio with all positions and their P&L details."""
    return await _call(account_service.get_portfolio)


@mcp.tool()
async def get_pnl() -> str:
    """Get today's P&L per account: daily, unrealized and realized."""
    return await _call(account_service.get_pnl)


# --- Position Tools ---


@mcp.tool()
async def get_positions() -> str:
    """Get all current positions with market price, value, and unrealized/realized P&L."""
    return await _call(position_service.get_positions)


@mcp.tool()
async def close_position(symbol: str) -> str:
    """Close an existing stock position. Cancels resting exit orders on it (e.g. a
    protective stop) first, then flattens with a market order in RTH or a
    marketable limit outside RTH.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
    """
    return await _call(lambda: position_service.close_position(_symbol.validate_python(symbol)))


@mcp.tool()
async def close_all_positions() -> str:
    """Close ALL open stock positions. Use with caution."""
    return await _call(position_service.close_all_positions)


# --- Market Data Tools ---


@mcp.tool()
async def get_stock_price(symbol: str) -> str:
    """Get the current market price for a stock.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
    """

    async def run():
        sym = _symbol.validate_python(symbol)
        return {"symbol": sym, "price": await market_service.get_price(sym)}

    return await _call(run)


@mcp.tool()
async def get_quote(symbol: str) -> str:
    """Get the live bid/ask/last and spread for a stock (use to price limit orders).

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
    """
    return await _call(lambda: market_service.get_quote(_symbol.validate_python(symbol)))


# --- Order Tools ---


@mcp.tool()
async def place_market_order(symbol: str, action: str, quantity: int) -> str:
    """Place a market order to buy or sell a stock.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
        quantity: Number of shares
    """

    async def run():
        r = MarketOrderRequest(symbol=symbol, action=action, quantity=quantity)
        return await order_service.place_market_order(r.symbol, r.action, r.quantity)

    return await _call(run)


@mcp.tool()
async def place_limit_order(
    symbol: str,
    action: str,
    quantity: int,
    limit_price: float,
    outside_rth: bool = False,
    tif: str = "DAY",
) -> str:
    """Place a limit order at a specific price.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
        quantity: Number of shares
        limit_price: The limit price for the order
        outside_rth: Allow execution in pre/after-hours sessions
        tif: Time in force: DAY, GTC, IOC, FOK or OPG
    """

    async def run():
        r = LimitOrderRequest(
            symbol=symbol,
            action=action,
            quantity=quantity,
            limit_price=limit_price,
            outside_rth=outside_rth,
            tif=tif,
        )
        return await order_service.place_limit_order(
            r.symbol, r.action, r.quantity, r.limit_price, outside_rth=r.outside_rth, tif=r.tif
        )

    return await _call(run)


@mcp.tool()
async def place_stop_order(
    symbol: str, action: str, quantity: int, stop_price: float, tif: str = "DAY"
) -> str:
    """Place a stop order that triggers at a specific price.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
        quantity: Number of shares
        stop_price: The stop trigger price
        tif: Time in force (GTC keeps a protective stop across days)
    """

    async def run():
        r = StopOrderRequest(
            symbol=symbol, action=action, quantity=quantity, stop_price=stop_price, tif=tif
        )
        return await order_service.place_stop_order(
            r.symbol, r.action, r.quantity, r.stop_price, tif=r.tif
        )

    return await _call(run)


@mcp.tool()
async def place_trailing_stop_order(
    symbol: str, action: str, quantity: int, trailing_percent: float, tif: str = "DAY"
) -> str:
    """Place a trailing stop order with a percentage trail.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
        quantity: Number of shares
        trailing_percent: Trailing stop percentage (e.g., 5.0 for 5%)
        tif: Time in force (GTC keeps the trail across days)
    """

    async def run():
        r = TrailingStopOrderRequest(
            symbol=symbol,
            action=action,
            quantity=quantity,
            trailing_percent=trailing_percent,
            tif=tif,
        )
        return await order_service.place_trailing_stop_order(
            r.symbol, r.action, r.quantity, r.trailing_percent, tif=r.tif
        )

    return await _call(run)


@mcp.tool()
async def place_bracket_order(
    symbol: str,
    action: str,
    quantity: int,
    limit_price: float,
    stop_loss_price: float,
    take_profit_price: float | None = None,
    tif: str = "DAY",
) -> str:
    """Place a limit entry with an attached stop-loss and optional take-profit, sent
    atomically so the position is never live without its stop.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY (stop below, target above) or SELL (stop above, target below)
        quantity: Number of shares
        limit_price: Entry limit price
        stop_loss_price: Protective stop trigger price
        take_profit_price: Optional profit-taking limit price
        tif: Time in force for all legs
    """

    async def run():
        r = BracketOrderRequest(
            symbol=symbol,
            action=action,
            quantity=quantity,
            limit_price=limit_price,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            tif=tif,
        )
        return await order_service.place_bracket_order(
            r.symbol,
            r.action,
            r.quantity,
            r.limit_price,
            r.stop_loss_price,
            take_profit_price=r.take_profit_price,
            tif=r.tif,
        )

    return await _call(run)


@mcp.tool()
async def place_quick_order(symbol: str, action: str) -> str:
    """Place a quick order using the configured dollar amount. Automatically calculates quantity and handles position reversal for shortable stocks.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
    """

    async def run():
        r = QuickOrderRequest(symbol=symbol, action=action)
        return await order_service.place_quick_order(r.symbol, r.action)

    return await _call(run)


@mcp.tool()
async def get_open_orders() -> str:
    """List all working orders (with prices, fill progress and any IB messages)."""
    return await _call(order_service.get_open_orders)


@mcp.tool()
async def get_order_status(order_id: int) -> str:
    """Get status, fill progress and rejection messages for one order.

    Args:
        order_id: The orderId returned when the order was placed
    """
    return await _call(lambda: order_service.get_order(order_id))


@mcp.tool()
async def get_executions() -> str:
    """List today's fills with commissions and realized P&L."""
    return await _call(order_service.get_executions)


@mcp.tool()
async def cancel_order(order_id: int) -> str:
    """Cancel one working order.

    Args:
        order_id: The orderId to cancel
    """
    return await _call(lambda: order_service.cancel_order(order_id))


@mcp.tool()
async def cancel_all_orders() -> str:
    """Cancel EVERY open order in the account (kill switch). Use with caution."""
    return await _call(order_service.cancel_all_orders)


# --- Watchlist Tools ---


@mcp.tool()
async def list_watchlists() -> str:
    """List all available watchlist names."""

    async def run():
        return {"watchlists": watchlist_service.list_watchlist_names()}

    return await _call(run)


@mcp.tool()
async def get_watchlist(name: str) -> str:
    """Get the symbols in a specific watchlist.

    Args:
        name: Watchlist name (e.g., rsi)
    """

    async def run():
        return {"name": name, "symbols": watchlist_service.get_watchlist(name)}

    return await _call(run)


@mcp.tool()
async def get_top_trade_rate(limit: int = 20) -> str:
    """Get IBKR's 'Top Trade Rate' US stocks via market scanner.

    Args:
        limit: Maximum number of symbols (default 20, max 50).
    """

    async def run():
        symbols = await watchlist_service.get_top_trade_rate(limit=max(1, min(limit, 50)))
        return {"name": "top-trade-rate", "symbols": symbols}

    return await _call(run)


if __name__ == "__main__":
    mcp.run()
