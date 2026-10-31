from typing import Annotated, Literal, Optional

from pydantic import BaseModel, BeforeValidator, Field


def _normalize(value):
    return value.strip().upper() if isinstance(value, str) else value


# Ticker symbol, normalized so "aapl " and "AAPL" address the same contract.
# Also used as the type of {symbol} path parameters.
Symbol = Annotated[str, BeforeValidator(_normalize), Field(min_length=1, max_length=12)]
# Case-insensitive on input ("buy" -> "BUY"); anything else is a 422.
Action = Annotated[Literal["BUY", "SELL"], BeforeValidator(_normalize)]


class OrderRequest(BaseModel):
    symbol: Symbol = Field(..., description="Stock symbol")
    action: Action = Field(..., description="BUY or SELL")


class MarketOrderRequest(OrderRequest):
    quantity: int = Field(..., gt=0, description="Number of shares")


class LimitOrderRequest(OrderRequest):
    quantity: int = Field(..., gt=0, description="Number of shares")
    limit_price: float = Field(..., gt=0, description="Limit price")
    outside_rth: bool = Field(False, description="Allow execution outside regular trading hours")
    tif: str = Field("DAY", description="Time in force (e.g. DAY)")
    exchange: str = Field("SMART", description="Routing exchange (e.g. SMART, OVERNIGHT)")
    wait_fill: bool = Field(False, description="Block until the order reaches a terminal state")


class StopOrderRequest(OrderRequest):
    quantity: int = Field(..., gt=0, description="Number of shares")
    stop_price: float = Field(..., gt=0, description="Stop price")


class TrailingStopOrderRequest(OrderRequest):
    quantity: int = Field(..., gt=0, description="Number of shares")
    trailing_percent: float = Field(..., gt=0, description="Trailing stop percentage")
    stop_price: Optional[float] = Field(
        None, gt=0,
        description="Optional initial stop price (trailStopPrice). For a SELL trail this is the "
                    "floor the stop starts at and only ratchets up from, never below.",
    )


class QuickOrderRequest(OrderRequest):
    pass
