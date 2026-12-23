"""The agents' models, prices and limits, in one place."""

import os
from dataclasses import dataclass

import app.core.config  # noqa: F401  reads .env, also when an agent is started by hand

TRADER = "claude-opus-5-6"
TRIAGE = "claude-haiku-5-5"


@dataclass(frozen=True)
class Price:
    """$ per million tokens. Above ``long_prompt`` prompt tokens every price is ``long_factor`` x."""

    input: float
    cache_write: float  # the 5-minute cache, the only one used
    cache_read: float
    output: float
    long_prompt: int | None = None
    long_factor: float = 1.0


# From the models' pages on platform.claude.com, read 2026-12-22. A model without a price can't be
# called: its cost would escape the daily cap.
PRICES = {
    TRADER: Price(4.0, 5.0, 0.20, 20.0),
    TRIAGE: Price(0.10, 0.125, 0.01, 0.50, long_prompt=100_000, long_factor=5.0),
}

# $ of model calls per New York day, all agents together, whatever account each trades. No new call
# starts once it is reached.
DEFAULT_DAILY_USD = 3
DAILY_CAP_USD = float(os.environ.get("AGENT_DAILY_USD") or DEFAULT_DAILY_USD)


@dataclass(frozen=True)
class Limits:
    """What one run may use. Reaching any of them ends the run without a decision."""

    turns: int = 10  # model calls
    seconds: float = 300.0  # checked before each model call
    output_tokens: int = 16_000  # per call, the model's thinking included


DEFAULT_LIMITS = Limits()


@dataclass(frozen=True)
class TradeLimits:
    """What an agent may do in one account. Code checks each of them before every order: the model
    can't change them, only be refused."""

    risk_usd: float  # lost if the stop fills at its level, at high conviction
    position_usd: float
    positions: int  # open at once
    entries_per_day: int
    day_loss_usd: float  # no new position once today's realized loss reaches it
    min_price: float = 5.0
    max_spread: float = 0.0025  # as a share of the price
    min_range: float = 0.01  # average daily range as a share of the price: a stock being taken over
    max_drift: float = 0.5  # the price since the model was shown it, in average daily ranges


# By the kind of account (/health ``mode``). There are none for "live_trading" on purpose: an agent
# can't trade a live account until somebody has decided them.
TRADE_LIMITS = {
    "paper_trading": TradeLimits(
        risk_usd=100, position_usd=2000, positions=5, entries_per_day=3, day_loss_usd=200
    ),
}
