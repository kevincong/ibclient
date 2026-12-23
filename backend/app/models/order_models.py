from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field, model_validator

from app.models.common import Symbol, normalize

# Case-insensitive on input ("buy" -> "BUY"); anything else is a 422.
Action = Annotated[Literal["BUY", "SELL"], BeforeValidator(normalize)]
# Time in force. GTC keeps a protective stop alive across sessions/days.
Tif = Annotated[Literal["DAY", "GTC", "IOC", "FOK", "OPG"], BeforeValidator(normalize)]
ExitTif = Annotated[Literal["DAY", "GTC"], BeforeValidator(normalize)]
# IB OCA types: 1 = cancel the others, 2 = reduce the others by the filled
# amount (with block), 3 = reduce (no block).
OcaType = Literal[1, 2, 3]
# Routing destination, e.g. SMART or OVERNIGHT.
Exchange = Annotated[str, BeforeValidator(normalize), Field(min_length=1, max_length=16)]


class OrderRequest(BaseModel):
    symbol: Symbol = Field(..., description="Stock symbol")
    action: Action = Field(..., description="BUY or SELL")


class ClosePositionRequest(BaseModel):
    shares: int | None = Field(
        None,
        description="Close at most these, signed (+ long, - short): the caller's part of a position "
        "others share. Default: the whole position",
    )


class SizedOrderRequest(OrderRequest):
    quantity: int = Field(..., gt=0, description="Number of shares")


class MarketOrderRequest(SizedOrderRequest):
    pass


class OnCloseOrderRequest(SizedOrderRequest):
    limit_price: float | None = Field(
        None, gt=0, description="Limit price: a limit-on-close (LOC); none = market-on-close (MOC)"
    )
    oca_group: str | None = Field(
        None,
        min_length=1,
        max_length=64,
        description="Join this OCA group, e.g. the position's protective stop (its ocaGroup from"
        " GET /orders/{id}): whichever fills first cancels or reduces the other",
    )
    oca_type: OcaType | None = Field(
        None,
        description="Default 3, reduce without block: IB rejects an on-close order in a blocking"
        " group (1 / 2), 'Invalid OCA handling method'; the stop it joins must carry the same type",
    )


class LimitOrderRequest(SizedOrderRequest):
    limit_price: float = Field(..., gt=0, description="Limit price")
    outside_rth: bool = Field(False, description="Allow execution outside regular trading hours")
    tif: Tif = Field("DAY", description="Time in force")
    exchange: Exchange = Field("SMART", description="Routing exchange (e.g. SMART, OVERNIGHT)")
    wait_fill: bool = Field(False, description="Block until the order reaches a terminal state")
    oca_group: str | None = Field(
        None,
        min_length=1,
        max_length=64,
        description="Join this OCA group (e.g. a bracket stop's ocaGroup from GET /orders/{id})",
    )
    oca_type: OcaType | None = Field(
        None, description="1 cancel others, 2 reduce others with block, 3 reduce without block"
    )


class StopOrderRequest(SizedOrderRequest):
    stop_price: float = Field(..., gt=0, description="Stop price")
    tif: Tif = Field("DAY", description="Time in force (GTC to keep the stop across days)")
    outside_rth: bool = Field(False, description="Allow the stop to trigger outside RTH")
    limit_price: float | None = Field(
        None,
        gt=0,
        description="Makes it a stop-limit (STP LMT): at the stop price a limit at this price "
        "goes out. IB ignores outside_rth on a plain stop, so only a stop-limit works in "
        "extended hours. At or below the stop for a SELL, at or above it for a BUY",
    )

    @model_validator(mode="after")
    def _limit_beyond_stop(self):
        if self.limit_price is not None:
            sell = self.action == "SELL"
            if (sell and self.limit_price > self.stop_price) or (
                not sell and self.limit_price < self.stop_price
            ):
                raise ValueError(
                    "limit_price must be at or below stop_price for a SELL, at or above for a BUY"
                )
        return self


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
    an attached protective stop.

    Optional extras for broker-side exit management:
    - ``oca_type``: explicit OCA type for the exit legs (2 = reduce the
      others by the filled amount), so more exit orders — e.g. a partial
      take-profit placed after the fill — can join the stop's group. TWS
      resizes attached children to the parent's quantity, so a partial
      take-profit can't be a bracket child.
    - ``stop_adjust_*``: an IB adjustable stop. When price touches
      ``stop_adjust_trigger_price`` IB itself moves the stop to
      ``stop_adjust_stop_price`` — as a plain stop, or, with
      ``stop_adjust_trailing_amount``, as a trailing stop starting there and
      trailing that many dollars behind the best price."""

    limit_price: float = Field(..., gt=0, description="Entry limit price")
    stop_loss_price: float = Field(..., gt=0, description="Stop-loss trigger price")
    take_profit_price: float | None = Field(None, gt=0, description="Optional take-profit limit")
    oca_type: OcaType | None = Field(None, description="Explicit OCA type for the exit legs")
    stop_adjust_trigger_price: float | None = Field(
        None, gt=0, description="Price that triggers the stop adjustment"
    )
    stop_adjust_stop_price: float | None = Field(
        None, gt=0, description="Stop price after the adjustment (e.g. breakeven)"
    )
    stop_adjust_trailing_amount: float | None = Field(
        None, gt=0, description="If set, the adjusted stop trails by this many dollars"
    )
    tif: Tif = Field("DAY", description="Time in force for all legs")
    exit_tif: ExitTif | None = Field(
        None,
        description="The exits' own time in force: GTC keeps them on later days (default: tif)",
    )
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
        trigger, adj = self.stop_adjust_trigger_price, self.stop_adjust_stop_price
        if (trigger is None) != (adj is None):
            raise ValueError("stop_adjust_trigger_price and stop_adjust_stop_price go together")
        if self.stop_adjust_trailing_amount is not None and trigger is None:
            raise ValueError("stop_adjust_trailing_amount needs a stop adjustment")
        if trigger is not None:
            # The trigger is on the profit side; the adjusted stop tightens the
            # original one but stays on the loss side of the trigger.
            ok = (
                trigger > self.limit_price and self.stop_loss_price < adj < trigger
                if buy
                else trigger < self.limit_price and trigger < adj < self.stop_loss_price
            )
            if not ok:
                side = (
                    "stop_loss < adjusted_stop < trigger"
                    if buy
                    else "trigger < adjusted_stop < stop_loss"
                )
                raise ValueError(f"{self.action} stop adjustment needs limit < trigger and {side}")
        return self


class QuickOrderRequest(OrderRequest):
    pass
