"""The agents' models, prices and limits, in one place."""

import os
from dataclasses import dataclass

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
DAILY_CAP_USD = float(os.environ.get("AGENT_DAILY_USD") or 15)


@dataclass(frozen=True)
class Limits:
    """What one run may use. Reaching any of them ends the run without a decision."""

    turns: int = 10  # model calls
    seconds: float = 300.0  # checked before each model call
    output_tokens: int = 16_000  # per call, the model's thinking included


DEFAULT_LIMITS = Limits()
