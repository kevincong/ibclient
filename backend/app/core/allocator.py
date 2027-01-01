"""How much each algo may trade today: a number its usual size is multiplied by.

The algos decide what to trade, this decides how much. Two parts, each with its own switch on the
dashboard, both off until the owner turns one on; until then every algo trades its usual size:

  * **the market's state**: algos that buy what has just fallen buy less when the market is calm and more
    when it is stressed, by VIX and VIX3M before the open (Nagel, RFS 2012: buying what others must sell
    pays more then). NOT PROVEN: of six algos tested on 2009-26 it made more dollars for two, but most of
    that came from being larger on the wilder days; at equal risk it is no better than chance.
  * **risk**: once a month, less for the algos whose results swing most. Tested on the same trades:
    a steadier total. More for those that did well lately was tested beside it and lost.

The two are multiplied, kept within the algo's own bounds and under one ceiling. Only purchases ask; no
exit or stop depends on it. Pure: ``services/algos/allocator_service`` reads the data and keeps the settings.
"""

from collections.abc import Mapping
from math import prod
from statistics import pstdev

from pydantic import BaseModel, Field, model_validator

STATES = ("CALM", "NORMAL", "STRESSED", "CRISIS")
RATIO_DAYS = 3  # sessions VIX / VIX3M is averaged over
RISK_DAYS = 126  # sessions of results a risk weight needs, as tested
PREVIEW_DAYS = 20  # from here on the dashboard shows what it would be
# Every trading algo asks for its size, and for each part somebody has decided whether it follows it (while
# the part's switch is on): None = it does, else the reason why not, which the dashboard shows beside the
# owner's own choice. A new algo needs a line here (tests/server/test_allocator.py). One that trades both ways, or
# buys as well as sells options, isn't one bet on the market's state: it follows it only once a test has
# shown that for each of its sides.
_YOUNG = "not tested: too few stressed days in its real trades so far"
DECIDED: dict[str, dict[str, str | None]] = {
    "low_close_rebound": {"by_state": None, "by_risk": None},
    "futures_trend": {
        "by_state": "places no orders: a shadow",
        "by_risk": "places no orders: a shadow",
    },
    "rsi_pullback": {"by_state": None, "by_risk": None},
    "vwap_reversion": {
        "by_state": "tested: good on 2015-26, not on 2009-14",
        "by_risk": None,
    },
    "gap_continuation": {"by_state": "its shorts did worse when stressed", "by_risk": None},
    "orb": {"by_state": "tested: no better than chance", "by_risk": None},
    "pairs_stat_arb": {
        "by_state": "tested: no better than chance; long and short together, one size for both",
        "by_risk": None,
    },
    "top_trade_rate": {"by_state": _YOUNG, "by_risk": None},
    "order_flow_imbalance": {
        "by_state": "trades both ways; better on nervous days, but not tested by state",
        "by_risk": None,
    },
    "news_sentiment": {"by_state": _YOUNG, "by_risk": None},
    "soxl_soxs": {"by_state": "it buys only after a falling day already", "by_risk": None},
    "agent_releases": {"by_state": "trades both ways, no results yet", "by_risk": None},
    "agent_desk": {"by_state": "trades both ways, no results yet", "by_risk": None},
    "etf_dual_momentum": {
        "by_state": "its own rule leaves shares in a falling market",
        "by_risk": "a few trades a year: their swing says little",
    },
    "month_end_treasury": {
        "by_state": "Treasuries at a month's end, not a bet on fear",
        "by_risk": "one trade a month: its swing says little",
    },
    "option_regime": {
        "by_state": "buys and sells premium, and picks which by volatility itself",
        "by_risk": "each trade's largest loss is fixed already",
    },
}
UNDECIDED: dict[str, str | None] = dict.fromkeys(("by_state", "by_risk"), "nobody has decided yet")


def reasons(key: str) -> dict[str, str | None]:
    """Why ``key`` doesn't follow a part as shipped; None where it does."""
    return DECIDED.get(key, UNDECIDED)


class Sizing(BaseModel):
    """One algo's: which parts it follows (while their switch is on) and its bounds."""

    model_config = {"extra": "forbid"}

    by_state: bool = False
    by_risk: bool = False
    least: float = Field(default=0.5, ge=0, le=2)
    most: float = Field(default=1.5, ge=0, le=2)

    @model_validator(mode="after")
    def _ordered(self):
        if self.least > self.most:
            raise ValueError("the smallest size is above the largest")
        return self


class Settings(BaseModel):
    model_config = {"extra": "forbid"}

    by_state: bool = False
    by_risk: bool = False
    ceiling: float = Field(
        default=1.5, ge=0, le=2, description="No algo trades more than this times its size"
    )
    state_sizes: dict[str, float] = Field(
        default_factory=lambda: {"CALM": 0.5, "NORMAL": 1.0, "STRESSED": 1.5, "CRISIS": 1.5}
    )
    algos: dict[str, Sizing] = Field(default_factory=dict, description="By key; else the defaults")

    @model_validator(mode="after")
    def _known(self):
        if set(self.state_sizes) != set(STATES) or not all(
            0 <= v <= 2 for v in self.state_sizes.values()
        ):
            raise ValueError(
                f"state_sizes needs a size from 0 to 2 for each of {', '.join(STATES)}"
            )
        return self

    def of(self, key: str) -> Sizing:
        why = reasons(key)
        return self.algos.get(key) or Sizing(
            by_state=why["by_state"] is None, by_risk=why["by_risk"] is None
        )


def classify(vix: Mapping[str, float], vix3m: Mapping[str, float], days: list[str]) -> str | None:
    """The market's state after ``days`` (the last RATIO_DAYS sessions) from closes by day. None without
    the last day's VIX. VIX over VIX3M means fear of the next weeks above that of the next months; without
    it VIX decides alone, and CALM, which needs both, is NORMAL."""
    if days[-1] not in vix:
        return None
    fear, ratio = vix[days[-1]], None
    if all(d in vix and vix3m.get(d) for d in days):
        ratio = sum(vix[d] / vix3m[d] for d in days) / len(days)
    inverted = ratio is not None and ratio >= 1.0
    if fear >= 35 or (fear >= 25 and inverted):
        return "CRISIS"
    if fear >= 25 or inverted:
        return "STRESSED"
    return "CALM" if fear < 15 and ratio is not None and ratio < 0.9 else "NORMAL"


def risk_weights(results: Mapping[str, list[float]], need: int = RISK_DAYS) -> dict[str, float]:
    """Each algo's weight from its last ``need`` sessions' dollars at its usual size (0 for a day without a
    trade): one over their standard deviation, 0.5 to 1.5 times the mean, then the mean set to 1. Only
    algos with that many sessions; {} with fewer than two of them, or for one that never moved."""
    swing = {k: pstdev(v[-need:]) for k, v in results.items() if len(v) >= need}
    raw = {k: 1 / s for k, s in swing.items() if s > 0}
    if len(raw) < 2:
        return {}
    mean = sum(raw.values()) / len(raw)
    kept = {k: min(1.5, max(0.5, v / mean)) for k, v in raw.items()}
    mean = sum(kept.values()) / len(kept)
    return {k: v / mean for k, v in kept.items()}


def size(key: str, settings: Settings, state: str | None, weights: Mapping[str, float]) -> float:
    """What ``key`` multiplies its usual size by. 1 with both parts off. With one on, but not followed or not
    known (no VIX, too few sessions), at most 1 and never more than the owner allows."""
    own, parts = settings.of(key), []
    if settings.by_state and own.by_state and state:
        parts.append(settings.state_sizes[state])
    if settings.by_risk and own.by_risk and key in weights:
        parts.append(weights[key])
    if not (settings.by_state or settings.by_risk):
        return 1.0
    if not parts:
        return min(1.0, settings.ceiling, own.most)
    return round(min(settings.ceiling, own.most, max(own.least, prod(parts))), 2)
