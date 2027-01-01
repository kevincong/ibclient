"""GET /market/history without ``use_rth``: a daily close is the regular session's."""

import pytest

from app.services.market.market_service import market_service
from conftest import api_request


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("bar_size=1%20day", True),
        ("bar_size=1%20week", True),
        ("bar_size=1%20month", True),
        ("bar_size=1%20min", False),
        ("bar_size=1%20hour", False),
        ("", False),  # 5-minute bars
        ("bar_size=1%20day&use_rth=false", False),  # what the caller asks for wins
        ("bar_size=1%20min&use_rth=true", True),
    ],
)
def test_daily_bars_default_to_the_regular_session(monkeypatch, query, expected):
    asked = []

    async def get_history(symbol, bar_size, duration, use_rth, *args, **kwargs):
        asked.append(use_rth)
        return []

    monkeypatch.setattr(market_service, "get_history", get_history)
    assert api_request("GET", f"/market/history/VGIT?{query}").status_code == 200
    assert asked == [expected]
