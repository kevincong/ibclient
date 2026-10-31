import sys
import os
import json
from contextlib import asynccontextmanager

from mcp.server.mcpserver import MCPServer

# Add backend to path so we can import app modules
sys.path.insert(0, os.path.dirname(__file__))

from app.core.ib_connection import ib_connection
from app.services.account_service import account_service
from app.services.market_service import market_service
from app.services.order_service import order_service
from app.services.position_service import position_service
from app.services.watchlist_service import watchlist_service


@asynccontextmanager
async def server_lifespan(server: MCPServer):
    """Connect to IBKR on startup, disconnect on shutdown."""
    # stdout is the MCP stdio protocol stream; diagnostics must go to stderr.
    print("MCP Server starting - connecting to IBKR...", file=sys.stderr)
    await ib_connection.connect()
    yield
    print("MCP Server shutting down - disconnecting from IBKR...", file=sys.stderr)
    await ib_connection.disconnect()


mcp = MCPServer(
    "IBKR Trading",
    instructions=(
        "You are a trading assistant connected to Interactive Brokers. "
        "You can view account info, manage positions, place orders, and check watchlists. "
        "Always confirm with the user before placing or closing orders. "
        "Use get_positions and get_account_profile to understand current state before trading."
    ),
    lifespan=server_lifespan,
)


# --- Connection Tools ---

@mcp.tool()
async def connect() -> str:
    """Connect or reconnect to IBKR TWS/Gateway."""
    try:
        result = await ib_connection.connect()
        if result and result.isConnected():
            return json.dumps({"status": "connected"})
        return json.dumps({"status": "failed", "message": "Could not connect to TWS/Gateway. Make sure it is running."})
    except Exception as e:
        return f"Error: {e}"


# --- Account Tools ---

@mcp.tool()
async def get_account_profile() -> str:
    """Get account summary including net liquidation value, cash, buying power, and gross position value."""
    try:
        result = await account_service.get_account_summary()
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
async def get_portfolio() -> str:
    """Get full portfolio with all positions and their P&L details."""
    try:
        result = await account_service.get_portfolio()
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error: {e}"


# --- Position Tools ---

@mcp.tool()
async def get_positions() -> str:
    """Get all current positions with market price, value, and unrealized/realized P&L."""
    try:
        result = await position_service.get_positions()
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
async def close_position(symbol: str) -> str:
    """Close an existing position for a stock symbol by placing a market order in the opposite direction.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
    """
    try:
        result = await position_service.close_position(symbol)
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
async def close_all_positions() -> str:
    """Close ALL open positions with market orders. Use with caution."""
    try:
        result = await position_service.close_all_positions()
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error: {e}"


# --- Order Tools ---

@mcp.tool()
async def get_stock_price(symbol: str) -> str:
    """Get the current market price for a stock.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
    """
    try:
        price = await market_service.get_price(symbol.upper())
        return json.dumps({"symbol": symbol, "price": price}, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
async def place_market_order(symbol: str, action: str, quantity: int) -> str:
    """Place a market order to buy or sell a stock.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
        quantity: Number of shares
    """
    try:
        result = await order_service.place_market_order(symbol, action, quantity)
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
async def place_limit_order(symbol: str, action: str, quantity: int, limit_price: float) -> str:
    """Place a limit order at a specific price.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
        quantity: Number of shares
        limit_price: The limit price for the order
    """
    try:
        result = await order_service.place_limit_order(symbol, action, quantity, limit_price)
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
async def place_stop_order(symbol: str, action: str, quantity: int, stop_price: float) -> str:
    """Place a stop order that triggers at a specific price.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
        quantity: Number of shares
        stop_price: The stop trigger price
    """
    try:
        result = await order_service.place_stop_order(symbol, action, quantity, stop_price)
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
async def place_trailing_stop_order(symbol: str, action: str, quantity: int, trailing_percent: float) -> str:
    """Place a trailing stop order with a percentage trail.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
        quantity: Number of shares
        trailing_percent: Trailing stop percentage (e.g., 5.0 for 5%)
    """
    try:
        result = await order_service.place_trailing_stop_order(symbol, action, quantity, trailing_percent)
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
async def place_quick_order(symbol: str, action: str) -> str:
    """Place a quick order using the configured dollar amount. Automatically calculates quantity and handles position reversal for shortable stocks.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
    """
    try:
        result = await order_service.place_quick_order(symbol, action)
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error: {e}"


# --- Watchlist Tools ---

@mcp.tool()
async def list_watchlists() -> str:
    """List all available watchlist names."""
    try:
        names = watchlist_service.list_watchlist_names()
        return json.dumps({"watchlists": names}, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
async def get_watchlist(name: str) -> str:
    """Get the symbols in a specific watchlist.

    Args:
        name: Watchlist name (e.g., rsi)
    """
    try:
        symbols = watchlist_service.get_watchlist(name)
        return json.dumps({"name": name, "symbols": symbols}, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
async def get_top_trade_rate(limit: int = 20) -> str:
    """Get IBKR's 'Top Trade Rate' US stocks via market scanner.

    Args:
        limit: Maximum number of symbols (default 20).
    """
    try:
        symbols = await watchlist_service.get_top_trade_rate(limit=limit)
        return json.dumps({"name": "top-trade-rate", "symbols": symbols}, indent=2)
    except Exception as e:
        return f"Error: {e}"


if __name__ == "__main__":
    mcp.run()