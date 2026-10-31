from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field, model_validator


def _normalize(value):
    return value.strip().upper() if isinstance(value, str) else value


# Ticker symbol, normalized so "aapl " and "AAPL" address the same contract.
# Also used as the type of {symbol} path parameters.
Symbol = Annotated[str, BeforeValidator(_normalize), Field(min_length=1, max_length=12)]
# Case-insensitive on input ("buy" -> "BUY"); anything else is a 422.
Action = Annotated[Literal["BUY", "SELL"], BeforeValidator(_normalize)]
# Time in force. GTC keeps a protective stop alive across sessions/days.
Tif = Annotated[Literal["DAY", "GTC", "IOC", "FOK", "OPG"], BeforeValidator(_normalize)]
# Routing destination, e.g. SMART or OVERNIGHT.
Exchange = Annotated[str, BeforeValidator(_normalize), Field(min_length=1, max_length=16)]


class OrderRequest(BaseModel):
    symbol: Symbol = Field(..., description="Stock symbol")
    action: Action = Field(..., description="BUY or SELL")


class SizedOrderRequest(OrderRequest):
    quantity: int = Field(..., gt=0, description="Number of shares")


class MarketOrderRequest(SizedOrderRequest):
    pass


class LimitOrderRequest(SizedOrderRequest):
    limit_price: float = Field(..., gt=0, description="Limit price")
    outside_rth: bool = Field(False, description="Allow execution outside regular trading hours")
    tif: Tif = Field("DAY", description="Time in force")
    exchange: Exchange = Field("SMART", description="Routing exchange (e.g. SMART, OVERNIGHT)")
    wait_fill: bool = Field(False, description="Block until the order reaches a terminal state")


class StopOrderRequest(SizedOrderRequest):
    stop_price: float = Field(..., gt=0, description="Stop price")
    tif: Tif = Field("DAY", description="Time in force (GTC to keep the stop across days)")
    outside_rth: bool = Field(False, description="Allow the stop to trigger outside RTH")


class TrailingStopOrderRequest(SizedOrderRequest):
    trailing_percent: float = Field(..., gt=0, lt=100, description="Trailing stop percentage")
    stop_price: float | None = Field(
        None,
        gt=0,
        description="Optional initial stop price (trailStopPrice). For a SELL trail this is the "
        "floor the stop starts at and only ratchets up from, never below.",
    )
    tif: Tif = Field("DAY", description="Time in force (GTC to keep the trail across days)")
    outside_rth: bool = Field(False, description="Allow the trail to trigger outside RTH")


class BracketOrderRequest(SizedOrderRequest):
    """Limit entry with an attached take-profit limit and stop-loss, submitted
    atomically: the exits only go live once the entry fills, and filling one
    exit cancels the other (OCA). Omit the take-profit for an entry with just
    an attached protective stop."""

    limit_price: float = Field(..., gt=0, description="Entry limit price")
    stop_loss_price: float = Field(..., gt=0, description="Stop-loss trigger price")
    take_profit_price: float | None = Field(None, gt=0, description="Optional take-profit limit")
    tif: Tif = Field("DAY", description="Time in force for all legs")
    outside_rth: bool = Field(False, description="Allow the legs to work outside RTH")
    wait_fill: bool = Field(False, description="Block until the entry reaches a terminal state")

    @model_validator(mode="after")
    def _prices_bracket_entry(self):
        buy = self.action == "BUY"
        stop_ok = (
            self.stop_loss_price < self.limit_price
            if buy
            else self.stop_loss_price > self.limit_price
        )
        tp = self.take_profit_price
        tp_ok = tp is None or (tp > self.limit_price if buy else tp < self.limit_price)
        if not (stop_ok and tp_ok):
            side = "stop_loss < limit < take_profit" if buy else "take_profit < limit < stop_loss"
            raise ValueError(f"{self.action} bracket needs {side}")
        return self


class QuickOrderRequest(OrderRequest):
    pass
