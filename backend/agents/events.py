"""What an agent is asked about: one piece of news on one stock."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Event:
    id: str
    symbol: str
    time: datetime  # when it could first be read, New York
    source: str  # e.g. "SEC 8-K"
    title: str
    text: str
