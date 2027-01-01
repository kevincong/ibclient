"""SEC Rule 201 state: the pure rule, GET /market/ssr/{symbol}, and agreement with the backtester's SsrBook."""

import asyncio
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.core.market import ssr
from app.core.market_calendar import NY
from app.services.market import market_service as market_mod
from app.services.market.market_service import market_service
from conftest import api_request
from tests.backtester.test_execq import _ssr_book


def test_the_rule_carry_over_today_and_unknown():
    assert (
        ssr.restricted(89.0, 100.0, 91.0, None) is True
    )  # yesterday fell to 89 <= 90: all of today
    assert ssr.restricted(95.0, 100.0, 100.0, 90.0) is True  # today at exactly 90% of the close
    assert ssr.restricted(95.0, 100.0, 100.0, 90.01) is False
    assert ssr.restricted(95.0, 100.0, 100.0, None) is False  # no regular-session trade yet
    assert ssr.restricted(None, 100.0, 100.0, 80.0) is None
    assert ssr.restricted(95.0, None, 100.0, 80.0) is None
    assert ssr.trigger_price(50.0) == pytest.approx(45.0)


def test_trading_days_skip_weekends_and_holidays():
    assert ssr.next_trading_day(date(2026, 12, 5)) == date(2026, 12, 7)  # Saturday -> Monday
    assert ssr.next_trading_day(date(2026, 12, 7)) == date(2026, 12, 7)
    assert ssr.previous_trading_day(date(2026, 11, 27)) == date(2026, 11, 25)  # Thanksgiving


def test_the_rule_agrees_with_the_backtesters_ssr_book(tmp_path):
    """The backtester keeps its own copy until the judges reading it have run: same answers on its
    fixture (11-30, after 09:32: DROP fell to 89.9 of a 100 close, CARRY's 11-27 low 89 <= 90)."""
    book = _ssr_book(tmp_path)
    t = datetime.fromisoformat("2026-11-30T09:32:30-05:00").timestamp()
    cases = {  # prev (low, close) 11-27, close 11-25, today's low so far
        "DROP": ((98.0, 100.0), 100.0, 89.9),
        "CARRY": ((89.0, 91.0), 100.0, 92.0),
        "CALM": ((98.0, 100.0), 100.0, 99.0),
    }
    for symbol, ((low, close), before, today) in cases.items():
        assert ssr.restricted(low, before, close, today) is book.restricted(symbol, t), symbol


def _service(monkeypatch, now, bars):
    service = market_mod.MarketService()
    calls = []

    async def stock(symbol):
        return SimpleNamespace(symbol=symbol, conId=1)

    async def history(contract, bar_size, duration, use_rth, what="TRADES", end=""):
        calls.append((bar_size, use_rth))
        return [
            {"date": d, "open": c, "high": c, "low": lo, "close": c, "volume": 1}
            for d, (lo, c) in bars.items()
        ]

    monkeypatch.setattr(market_mod.contracts, "stock", stock)
    monkeypatch.setattr(service, "get_contract_history", history)
    monkeypatch.setattr(
        market_mod, "now_ny", lambda: datetime.fromisoformat(now).replace(tzinfo=NY)
    )
    return service, calls


CALM = {"2026-12-03": (99.0, 100.0), "2026-12-04": (98.0, 100.0)}


def test_a_weekend_reports_the_next_session_from_the_last_two(monkeypatch):
    service, calls = _service(
        monkeypatch, "2026-12-05T23:00", {"2026-12-03": (99.0, 100.0), "2026-12-04": (88.0, 90.0)}
    )
    got = asyncio.run(service.get_ssr("ABC"))
    assert got["day"] == "2026-12-07" and got["restricted"] is True and got["carried_over"] is True
    assert got["triggered_today"] is False and got["trigger_price"] == pytest.approx(81.0)
    assert calls == [("1 day", True)]
    asyncio.run(service.get_ssr("ABC"))
    assert len(calls) == 1  # cached


def test_a_regular_session_drop_today(monkeypatch):
    bars = CALM | {"2026-12-07": (89.5, 95.0)}
    service, _ = _service(monkeypatch, "2026-12-07T11:00", bars)
    got = asyncio.run(service.get_ssr("ABC"))
    assert got["restricted"] is True and got["carried_over"] is False
    assert got["triggered_today"] is True and got["today_low"] == 89.5


def test_before_the_open_todays_bar_is_ignored(monkeypatch):
    service, _ = _service(monkeypatch, "2026-12-07T08:00", CALM | {"2026-12-07": (50.0, 50.0)})
    got = asyncio.run(service.get_ssr("ABC"))
    assert (
        got["restricted"] is False and got["triggered_today"] is False and got["today_low"] is None
    )


def test_unknown_when_todays_or_the_previous_bars_are_missing(monkeypatch):
    service, _ = _service(monkeypatch, "2026-12-07T11:00", CALM)  # open, no bar for today
    got = asyncio.run(service.get_ssr("ABC"))
    assert got["restricted"] is None and got["triggered_today"] is None
    service, _ = _service(monkeypatch, "2026-12-07T11:00", {"2026-12-04": (98.0, 100.0)})
    assert asyncio.run(service.get_ssr("ABC"))["restricted"] is None


def test_the_route_answers_with_the_state(monkeypatch):
    service, _ = _service(monkeypatch, "2026-12-05T23:00", CALM)
    monkeypatch.setattr(market_service, "get_ssr", service.get_ssr)
    body = api_request("GET", "/market/ssr/abc").json()
    assert (
        body["success"] and body["data"]["symbol"] == "ABC" and body["data"]["restricted"] is False
    )


def test_the_trigger_price_is_reported_without_float_noise(monkeypatch):
    """0.9 x 12.94 is 11.645999999999999 in floats; the route reports 11.646."""
    service, _ = _service(
        monkeypatch, "2026-12-05T23:00", {"2026-12-03": (12.5, 12.6), "2026-12-04": (12.8, 12.94)}
    )
    got = asyncio.run(service.get_ssr("ABC"))
    assert 0.9 * 12.94 != 11.646 and got["trigger_price"] == 11.646
    assert repr(got["trigger_price"]) == "11.646"
