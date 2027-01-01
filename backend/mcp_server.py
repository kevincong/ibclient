import json
import os
import sys
from contextlib import asynccontextmanager

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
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
# IBKR allows 100 simultaneous market-data lines per account, shared with the
# backend (50 by default) and TWS. An MCP server only snapshots and several run
# at once, so each keeps 10 (an option chain is read in batches that fit).
os.environ.setdefault("IB_MAX_MKT_LINES", "10")

from app.core.ib.ib_connection import ib_connection
from app.core.market_calendar import now_ny, session
from app.core.orders import day_loss
from app.core.orders.order_tags import ORDER_REF
from app.models.common import Symbol
from app.models.option_models import (
    OptionCloseRequest,
    OptionLegsOrderRequest,
    OptionLegsPreviewRequest,
    OptionStrategyOrderRequest,
    OptionStrategyPreviewRequest,
)
from app.models.order_models import (
    BracketOrderRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    QuickOrderRequest,
    StopOrderRequest,
    TrailingStopOrderRequest,
)
from app.services.account_service import account_service
from app.services.algos.algo_service import algo_service
from app.services.company.earnings_service import earnings_service
from app.services.company.fundamentals_service import fundamentals_service
from app.services.company.short_interest_service import short_interest_service
from app.services.market import data_feed
from app.services.market.market_service import market_service
from app.services.market.option_service import option_service
from app.services.market.watchlist_service import watchlist_service
from app.services.orders.order_service import order_service
from app.services.orders.position_service import position_service

_symbol = TypeAdapter(Symbol)
MCP_ORDER_REF = "manual:mcp"


@asynccontextmanager
async def server_lifespan(_server: MCPServer):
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
        "IBKR mobile app is logged in on the same username), warn that quotes may be delayed. "
        "For options: analyze_option_regime picks a strategy from the trend and IV; always "
        "preview (preview_option_strategy / preview_option_order) and show the user the legs, "
        "net debit/credit and max loss before placing."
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


# --- What a tool may do ---


def _tool(title: str, *, reads: bool, trades: bool):
    """Registers a tool with MCP's hints: Claude's apps go by them when they decide whether to ask the user
    first. Always say it: Claude Code takes a tool without a hint for a harmless one."""
    hints = ToolAnnotations(read_only_hint=reads, destructive_hint=trades)
    return mcp.tool(title=title, annotations=hints)


def _reads(title: str):
    """Only looks: no order, nothing changed in the account."""
    return _tool(title, reads=True, trades=False)


def _trades(title: str):
    """Sends or cancels orders, or closes positions."""
    return _tool(title, reads=False, trades=True)


# --- Connection Tools ---


@_tool("Connect to TWS", reads=False, trades=False)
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


@_reads("Connection and algo status")
async def get_status() -> str:
    """Platform status: IBKR connection (and this server's client id; when it is down,
    ``connect_error`` says why TWS refused it and what to do), whether
    market data is live, the US market session, and which algos are running
    and which symbols each one owns. ``ib_runtime`` is ib_async's own count of this
    server's IB requests (answered / refused / timed out ...), throttling, streams and
    IB's error / warning codes since it connected: read it when a tool times out.
    Check before placing or closing orders."""

    async def run():
        await data_feed.probe_if_due()  # this process's own feed check
        now = now_ny()
        algos = algo_service.list_algos()
        owners: dict[str, list[str]] = {}
        for a in algos:
            for sym in a["owned"]:
                owners.setdefault(sym, []).append(a["title"])
        return {
            "connection": {
                "connected": ib_connection.connected,
                "ib_server_connected": ib_connection.connected and ib_connection.server_connected,
                "mode": ib_connection.mode,
                "client_id": ib_connection.client_id,
                # TWS's API server version (None while disconnected): includeEarly needs 228+
                "server_version": ib_connection.server_version,
                # why TWS refused this server's connection and what to do (e.g. 10141: accept
                # the paper-trading disclaimer in TWS); None while connected
                "connect_error": None if ib_connection.connected else ib_connection.connect_error,
            },
            # this server's own IB session, as /health reports the backend's
            "ib_runtime": ib_connection.runtime_status(),
            "market_data": data_feed.market_data_status(),
            # set once the account passed its day loss limit: a live one then opens nothing new
            "day_loss_hit": day_loss.hit_today(),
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


@_reads("Account summary")
async def get_account_profile() -> str:
    """Get account summary: net liquidation, cash, buying power, gross position value, margin."""
    return await _call(account_service.get_account_summary)


@_reads("Portfolio")
async def get_portfolio() -> str:
    """Get full portfolio with all positions and their P&L details."""
    return await _call(account_service.get_portfolio)


@_reads("Today's profit and loss")
async def get_pnl() -> str:
    """Get today's P&L per account: daily, unrealized and realized."""
    return await _call(account_service.get_pnl)


# --- Position Tools ---


@_reads("Positions")
async def get_positions() -> str:
    """Get all current positions with market price, value, and unrealized/realized P&L."""
    return await _call(position_service.get_positions)


@_trades("Close a stock position")
async def close_position(symbol: str) -> str:
    """Close an existing stock position. Cancels resting exit orders on it (e.g. a
    protective stop) first, then flattens with a market order in RTH or a
    marketable limit outside RTH.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
    """
    return await _call(lambda: position_service.close_position(_symbol.validate_python(symbol)))


@_trades("Close ALL stock positions")
async def close_all_positions() -> str:
    """Close ALL open stock positions. Use with caution."""
    return await _call(position_service.close_all_positions)


# --- Market Data Tools ---


@_reads("Stock price")
async def get_stock_price(symbol: str) -> str:
    """Get the current market price for a stock.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
    """

    async def run():
        sym = _symbol.validate_python(symbol)
        return {"symbol": sym, "price": await market_service.get_price(sym)}

    return await _call(run)


@_reads("Stock quote (bid / ask)")
async def get_quote(symbol: str) -> str:
    """Get the live bid/ask/last and spread for a stock (use to price limit orders).

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
    """
    return await _call(lambda: market_service.get_quote(_symbol.validate_python(symbol)))


@_reads("Company figures (revenue, profit, cash, shares)")
async def get_fundamentals(symbol: str, as_of: str | None = None, quarters: int = 4) -> str:
    """What a company has reported to the SEC: the latest quarter, the same quarter a year before,
    the last four quarters together, the balance sheet, growth and the last quarters one by one.
    Amounts are in ``currency``, whole units. Updated once a day after the close; no analyst
    estimates. ``null`` = not reported. ``last_filed`` tells how old the news is.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT); funds have no figures
        as_of: only what was filed before this day (YYYY-MM-DD); default today
        quarters: how many quarters to list (1-40)
    """

    async def run():
        return fundamentals_service.get(
            _symbol.validate_python(symbol), as_of, max(1, min(quarters, 40))
        )

    return await _call(run)


@_reads("Shares sold short")
async def get_short_interest(symbol: str, periods: int = 6) -> str:
    """How many shares of a stock are sold short, from FINRA's counts (twice a month, about two weeks
    old): shares, days to cover (at the average volume) and the change since the count before
    (none after a split: ``split``).

    Args:
        symbol: Stock or ETF ticker symbol (e.g., AAPL, SPY)
        periods: how many counts to list (1-48)
    """

    async def run():
        return short_interest_service.get(
            _symbol.validate_python(symbol), periods=max(1, min(periods, 48))
        )

    return await _call(run)


@_reads("Next earnings dates")
async def get_earnings(symbol: str | None = None, days: int = 7) -> str:
    """When a company reports its next results (day, and before the open / during the day / after the
    close), or without a symbol everybody who reports in the next days. Expected dates: they can
    still move. ``taken`` is the day the calendar was read.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL); leave out for the whole calendar
        days: how many days ahead the calendar goes (0-60), without a symbol
    """

    async def run():
        if symbol:
            return earnings_service.next(_symbol.validate_python(symbol))
        return earnings_service.calendar(max(0, min(days, 60)))

    return await _call(run)


# --- Order Tools ---


@_trades("Send a market order")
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


@_trades("Send a limit order")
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


@_trades("Send a stop order")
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


@_trades("Send a trailing stop")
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


@_trades("Send an entry with its stop and target")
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


@_trades("Send a quick order")
async def place_quick_order(symbol: str, action: str) -> str:
    """Place a quick order using the configured dollar amount. Automatically calculates quantity and handles position reversal for shortable stocks. A market order in regular hours; outside them a marketable limit off the bid / ask (routed to the overnight venue at night), so it trades now instead of waiting for the open.

    Args:
        symbol: Stock ticker symbol (e.g., AAPL, MSFT)
        action: BUY or SELL
    """

    async def run():
        r = QuickOrderRequest(symbol=symbol, action=action)
        return await order_service.place_quick_order(r.symbol, r.action)

    return await _call(run)


@_reads("Working orders")
async def get_open_orders() -> str:
    """List all working orders (with prices, fill progress and any IB messages)."""
    return await _call(order_service.get_open_orders)


@_reads("Status of one order")
async def get_order_status(order_id: int) -> str:
    """Get status, fill progress and rejection messages for one order.

    Args:
        order_id: The orderId returned when the order was placed
    """
    return await _call(lambda: order_service.get_order(order_id))


@_reads("Today's fills")
async def get_executions() -> str:
    """List today's fills with commissions and realized P&L."""
    return await _call(order_service.get_executions)


@_trades("Cancel one order")
async def cancel_order(order_id: int) -> str:
    """Cancel one working order.

    Args:
        order_id: The orderId to cancel
    """
    return await _call(lambda: order_service.cancel_order(order_id))


@_trades("Cancel ALL orders")
async def cancel_all_orders() -> str:
    """Cancel EVERY open order in the account (kill switch). Use with caution."""
    return await _call(order_service.cancel_all_orders)


# --- Watchlist Tools ---


@_reads("Watchlists")
async def list_watchlists() -> str:
    """List all available watchlist names."""

    async def run():
        return {"watchlists": watchlist_service.list_watchlist_names()}

    return await _call(run)


@_reads("Symbols of a watchlist")
async def get_watchlist(name: str) -> str:
    """Get the symbols in a specific watchlist.

    Args:
        name: Watchlist name (e.g., rsi)
    """

    async def run():
        return {"name": name, "symbols": watchlist_service.get_watchlist(name)}

    return await _call(run)


@_reads("Busiest US stocks")
async def get_top_trade_rate(limit: int = 20) -> str:
    """Get IBKR's 'Top Trade Rate' US stocks via market scanner.

    Args:
        limit: Maximum number of symbols (default 20, max 50).
    """

    async def run():
        symbols = await watchlist_service.get_top_trade_rate(limit=max(1, min(limit, 50)))
        return {"name": "top-trade-rate", "symbols": symbols}

    return await _call(run)


# --- Options Tools ---


@_reads("Options strategies")
async def list_option_strategies() -> str:
    """The option strategy catalog (legs by target delta, target DTE) and the
    trend × volatility playbook that maps a market regime to a strategy."""

    async def run():
        return option_service.catalog()

    return await _call(run)


@_reads("Trend, volatility and the options strategy that fits")
async def analyze_option_regime(symbol: str) -> str:
    """Classify the underlying's trend (strong up/uptrend/range/downtrend/strong
    down via EMA20/50, slope, ROC and ADX), volatility (IV rank, else realized
    vol rank: low/normal/high) and squeeze state, and the option strategy that
    regime calls for, with alternatives and a rationale.

    Args:
        symbol: Underlying ticker (e.g., AAPL, SPY)
    """

    async def run():
        return await option_service.get_regime(_symbol.validate_python(symbol))

    return await _call(run)


@_reads("Option expirations and strikes")
async def get_option_chain(symbol: str) -> str:
    """Listed option expirations (YYYYMMDD) and strikes for an underlying.

    Args:
        symbol: Underlying ticker
    """

    async def run():
        return await option_service.get_chain(_symbol.validate_python(symbol))

    return await _call(run)


@_reads("Option quotes and greeks")
async def get_option_quotes(
    symbol: str,
    expiry: str | None = None,
    right: str = "both",
    strikes: list[float] | None = None,
    around: int = 6,
) -> str:
    """Option bid/ask/mid, implied vol and greeks for one expiration.

    Args:
        symbol: Underlying ticker
        expiry: Expiration YYYYMMDD (default: the one nearest 30 days out)
        right: C, P or both
        strikes: Specific strikes (default: `around` strikes each side of spot)
        around: Strikes each side of spot when strikes is omitted (1-15)
    """

    async def run():
        r = right.strip().upper()
        if r not in ("C", "P", "BOTH"):
            raise ValueError("right must be C, P or both")
        return await option_service.get_quotes(
            _symbol.validate_python(symbol),
            expiry,
            "both" if r == "BOTH" else r,
            strikes,
            max(1, min(around, 15)),
        )

    return await _call(run)


@_reads("Preview an options strategy (no order)")
async def preview_option_strategy(
    symbol: str,
    strategy: str = "auto",
    quantity: int = 1,
    dte: int | None = None,
    expiry: str | None = None,
    back_expiry: str | None = None,
    max_risk: float | None = None,
) -> str:
    """Build a strategy from live quotes WITHOUT placing it: legs, net mid /
    natural price (+debit / -credit), position greeks, max profit / max loss,
    breakevens and probability of profit.

    Args:
        symbol: Underlying ticker
        strategy: auto (what the current regime recommends) or a catalog name, e.g.
            bull_call_spread, bull_put_spread, iron_condor, long_straddle, call_calendar,
            cash_secured_put, or for shares already held covered_call, protective_put, collar
        quantity: Number of strategy units
        dte: Target days to expiry (default: the strategy's own target)
        expiry: Exact front expiration YYYYMMDD
        back_expiry: Calendar back-month expiration YYYYMMDD
        max_risk: Size by risk instead: as many units as fit this max loss in dollars
    """

    async def run():
        r = OptionStrategyPreviewRequest(
            symbol=symbol,
            strategy=strategy,
            quantity=quantity,
            dte=dte,
            expiry=expiry,
            back_expiry=back_expiry,
            max_risk=max_risk,
        )
        return await option_service.build_strategy(
            r.symbol, r.strategy, r.quantity, r.dte, r.expiry, r.back_expiry, max_risk=r.max_risk
        )

    return await _call(run)


@_trades("Send an options strategy")
async def place_option_strategy(
    symbol: str,
    strategy: str = "auto",
    quantity: int = 1,
    dte: int | None = None,
    expiry: str | None = None,
    back_expiry: str | None = None,
    price_mode: str = "mid",
    limit_price: float | None = None,
    tif: str = "DAY",
    max_risk: float | None = None,
) -> str:
    """Build a strategy from fresh quotes and send it as ONE combo limit order
    (all legs fill together). Preview first and confirm with the user.

    Args:
        symbol: Underlying ticker
        strategy: auto or a catalog name (see list_option_strategies)
        quantity: Number of strategy units
        dte: Target days to expiry
        expiry: Exact front expiration YYYYMMDD
        back_expiry: Calendar back-month expiration YYYYMMDD
        price_mode: mid (default) or natural (pay the touch)
        limit_price: Explicit net premium per share: + debit, - credit
        tif: DAY or GTC
        max_risk: Size by risk: as many units as fit this max loss in dollars
    """

    async def run():
        r = OptionStrategyOrderRequest(
            symbol=symbol,
            strategy=strategy,
            quantity=quantity,
            dte=dte,
            expiry=expiry,
            back_expiry=back_expiry,
            price_mode=price_mode,
            limit_price=limit_price,
            tif=tif,
            max_risk=max_risk,
        )
        return await option_service.place_strategy(
            r.symbol,
            r.strategy,
            r.quantity,
            r.dte,
            r.expiry,
            r.back_expiry,
            price_mode=r.price_mode,
            limit_price=r.limit_price,
            tif=r.tif,
            max_risk=r.max_risk,
        )

    return await _call(run)


@_reads("Preview option legs (no order)")
async def preview_option_order(symbol: str, legs: list[dict], quantity: int = 1) -> str:
    """Price explicit option legs WITHOUT placing them (same output as
    preview_option_strategy).

    Args:
        symbol: Underlying ticker
        legs: 1-4 legs, each {"expiry": "YYYYMMDD", "strike": 200, "right": "C",
            "action": "BUY", "ratio": 1}
        quantity: Number of units
    """

    async def run():
        r = OptionLegsPreviewRequest(symbol=symbol, legs=legs, quantity=quantity)
        priced, _ = await option_service.price_legs(
            r.symbol, [leg.model_dump() for leg in r.legs], r.quantity
        )
        return priced

    return await _call(run)


@_trades("Send an options order")
async def place_option_order(
    symbol: str,
    legs: list[dict],
    quantity: int = 1,
    price_mode: str = "mid",
    limit_price: float | None = None,
    tif: str = "DAY",
    allow_undefined_risk: bool = False,
) -> str:
    """Place explicit option legs as one order: a single option, or a combo
    whose limit is the signed net premium (+ debit / - credit). Also closes or
    rolls existing legs (sell what you hold / buy back what you're short). Orders
    that leave short calls uncovered by longer-dated calls or held shares are
    refused unless allow_undefined_risk. Confirm first.

    Args:
        symbol: Underlying ticker
        legs: 1-4 legs, each {"expiry", "strike", "right" (C/P), "action" (BUY/SELL), "ratio"}
        quantity: Number of contracts / combo units
        price_mode: mid or natural
        limit_price: Explicit signed net premium per share
        tif: DAY or GTC
        allow_undefined_risk: Allow uncovered short calls
    """

    async def run():
        r = OptionLegsOrderRequest(
            symbol=symbol,
            legs=legs,
            quantity=quantity,
            price_mode=price_mode,
            limit_price=limit_price,
            tif=tif,
            allow_undefined_risk=allow_undefined_risk,
        )
        return await option_service.place_legs_order(
            r.symbol,
            [leg.model_dump() for leg in r.legs],
            r.quantity,
            price_mode=r.price_mode,
            limit_price=r.limit_price,
            tif=r.tif,
            allow_undefined_risk=r.allow_undefined_risk,
        )

    return await _call(run)


@_reads("Option positions")
async def get_option_positions() -> str:
    """Open option positions with strike, right, expiry, DTE and P&L."""

    async def run():
        return option_service.get_positions()

    return await _call(run)


@_trades("Close an option position")
async def close_option_position(
    con_id: int, price_mode: str = "natural", limit_price: float | None = None
) -> str:
    """Close one option position (by its conId from get_option_positions) with
    a limit order; resting orders on the exit side are cancelled first.

    Args:
        con_id: The option contract's conId
        price_mode: natural (at the touch, default) or mid
        limit_price: Explicit per-share premium
    """

    async def run():
        r = OptionCloseRequest(price_mode=price_mode, limit_price=limit_price)
        return await option_service.close_position(con_id, r.price_mode, r.limit_price)

    return await _call(run)


if __name__ == "__main__":
    mcp.run()
