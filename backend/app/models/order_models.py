from typing import Optional

from pydantic import BaseModel, Field

class MarketOrderRequest(BaseModel):
    symbol: str = Field(..., description="Stock symbol")
    action: str = Field(..., description="BUY or SELL")
    quantity: int = Field(..., gt=0, description="Number of shares")

class LimitOrderRequest(BaseModel):
    symbol: str = Field(..., description="Stock symbol")
    action: str = Field(..., description="BUY or SELL")
    quantity: int = Field(..., gt=0, description="Number of shares")
    limit_price: float = Field(..., gt=0, description="Limit price")
    outside_rth: bool = Field(False, description="Allow execution outside regular trading hours")
    tif: str = Field("DAY", description="Time in force (e.g. DAY)")
    exchange: str = Field("SMART", description="Routing exchange (e.g. SMART, OVERNIGHT)")
    wait_fill: bool = Field(False, description="Block until the order reaches a terminal state")

class StopOrderRequest(BaseModel):
    symbol: str = Field(..., description="Stock symbol")
    action: str = Field(..., description="BUY or SELL")
    quantity: int = Field(..., gt=0, description="Number of shares")
    stop_price: float = Field(..., gt=0, description="Stop price")

class TrailingStopOrderRequest(BaseModel):
    symbol: str = Field(..., description="Stock symbol")
    action: str = Field(..., description="BUY or SELL")
    quantity: int = Field(..., gt=0, description="Number of shares")
    trailing_percent: float = Field(..., gt=0, description="Trailing stop percentage")
    stop_price: Optional[float] = Field(
        None, gt=0,
        description="Optional initial stop price (trailStopPrice). For a SELL trail this is the "
                    "floor the stop starts at and only ratchets up from, never below.",
    )

class QuickOrderRequest(BaseModel):
    symbol: str = Field(..., description="Stock symbol")
    action: str = Field(..., description="BUY or SELL")
