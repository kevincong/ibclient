from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, model_validator

from app.core.market.option_strategies import STRATEGIES
from app.models.common import Symbol, normalize
from app.models.order_models import Action


def _right(value):
    value = normalize(value)
    return {"CALL": "C", "PUT": "P"}.get(value, value)


def _strategy(value: str) -> str:
    value = value.strip().lower()
    if value != "auto" and value not in STRATEGIES:
        raise ValueError(f"unknown strategy; use auto or one of: {', '.join(STRATEGIES)}")
    return value


# C / P (also accepts call / put, any case).
Right = Annotated[Literal["C", "P"], BeforeValidator(_right)]
# Expiration date as IB writes it.
Expiry = Annotated[str, Field(pattern=r"^\d{8}$", description="Expiration date YYYYMMDD")]
StrategyName = Annotated[str, AfterValidator(_strategy)]
# Where an unpriced order's limit goes: the net mid, or the natural price
# (pay the ask on buys, take the bid on sells — marketable).
PriceMode = Literal["mid", "natural"]
# Options: DAY or GTC only.
OptionTif = Annotated[Literal["DAY", "GTC"], BeforeValidator(normalize)]


class OptionLeg(BaseModel):
    expiry: Expiry
    strike: float = Field(..., gt=0)
    right: Right
    action: Action
    ratio: int = Field(1, ge=1, le=10)


class _OptionOrderCommon(BaseModel):
    quantity: int = Field(1, ge=1, le=500, description="Number of contracts / combo units")
    price_mode: PriceMode = Field("mid", description="Limit at the net mid or natural price")
    limit_price: float | None = Field(
        None,
        description="Net premium per share per unit: + debit paid, - credit received "
        "(overrides price_mode)",
    )
    tif: OptionTif = "DAY"
    wait_fill: bool = Field(False, description="Block until the order reaches a terminal state")

    @model_validator(mode="after")
    def _nonzero_limit(self):
        if self.limit_price is not None and self.limit_price == 0:
            raise ValueError("limit_price must be non-zero (+debit / -credit)")
        return self


class OptionLegsPreviewRequest(BaseModel):
    symbol: Symbol
    legs: list[OptionLeg] = Field(..., min_length=1, max_length=4)
    quantity: int = Field(1, ge=1, le=500)

    @model_validator(mode="after")
    def _distinct_legs(self):
        keys = [(leg.expiry, leg.strike, leg.right) for leg in self.legs]
        if len(set(keys)) != len(keys):
            raise ValueError("each leg must be a different option (expiry, strike, right)")
        return self


class OptionLegsOrderRequest(_OptionOrderCommon, OptionLegsPreviewRequest):
    allow_undefined_risk: bool = Field(
        False, description="Allow leaving short calls uncovered (unlimited loss)"
    )


class OptionStrategyPreviewRequest(BaseModel):
    symbol: Symbol
    strategy: StrategyName = Field("auto", description="Catalog strategy, or auto (regime pick)")
    quantity: int = Field(1, ge=1, le=500)
    dte: int | None = Field(None, ge=1, le=730, description="Target days to (front) expiry")
    expiry: Expiry | None = Field(None, description="Exact (front) expiration")
    back_expiry: Expiry | None = Field(None, description="Calendar back-month expiration")
    max_risk: float | None = Field(
        None, gt=0, description="Size by risk: as many units as fit this max loss ($)"
    )


class OptionStrategyOrderRequest(_OptionOrderCommon, OptionStrategyPreviewRequest):
    allow_undefined_risk: bool = Field(
        False,
        description="Allow leaving short calls uncovered (e.g. a covered call without shares)",
    )


class OptionCloseRequest(BaseModel):
    price_mode: PriceMode = Field("natural", description="natural = at the touch (marketable)")
    limit_price: float | None = Field(None, gt=0, description="Per-share premium limit")
