from typing import Annotated

from pydantic import BeforeValidator, Field


def normalize(value):
    return value.strip().upper() if isinstance(value, str) else value


# Ticker symbol, normalized so "aapl " and "AAPL" address the same contract.
# Also used as the type of {symbol} path parameters.
Symbol = Annotated[str, BeforeValidator(normalize), Field(min_length=1, max_length=12)]
