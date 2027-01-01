"""Hedge suggestions for the dashboard's Protect card (core/orders/hedge_math.py,
services/orders/hedge_service.py, GET /positions/hedge/{symbol})."""

import asyncio
import math
import random
from datetime import date, timedelta

import pytest

from app.core.errors import BadRequestError
from app.core.orders import hedge_math
from app.services.orders import hedge_service as hedge_mod
from conftest import api_request


def _bars(closes, first=date(2025, 1, 2), spread=0.0):
    out, d = [], first
    for c in closes:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(
            {
                "date": str(d),
                "open": c,
                "high": c + spread,
                "low": c - spread,
                "close": c,
                "volume": 1,
            }
        )
        d += timedelta(days=1)
    return out


def _walk(returns, start=100.0):
    closes = [start]
    for r in returns:
        closes.append(closes[-1] * math.exp(r))
    return closes


def test_atr_uses_the_previous_close_for_gaps():
    bars = _bars([100, 100, 110], spread=1.0)  # day 2 gaps up 10 from a 100 close
    assert hedge_math.atr(bars, 2) == pytest.approx((2.0 + 11.0) / 2)
    assert hedge_math.atr(bars, 3) is None


def test_beta_and_correlation_recover_a_known_relation():
    rng = random.Random(4)
    market = [rng.gauss(0, 0.01) for _ in range(2000)]
    own = [rng.gauss(0, 0.01) for _ in range(2000)]
    stock = [1.5 * m + o for m, o in zip(market, own, strict=True)]
    beta, corr = hedge_math.beta_corr(
        *hedge_math.aligned_returns(_bars(_walk(stock)), _bars(_walk(market)))
    )
    assert beta == pytest.approx(1.5, abs=0.1)
    # corr^2 = 2.25 / (2.25 + 1)
    assert corr**2 == pytest.approx(2.25 / 3.25, abs=0.05)
    assert hedge_math.beta_corr([0.01] * 10, [0.01] * 10) is None  # too few


def test_aligned_returns_skip_days_one_series_lacks():
    a = _bars([100, 101, 102, 103])
    b = [r for i, r in enumerate(_bars([50, 51, 52, 53])) if i != 2]
    ra, rb = hedge_math.aligned_returns(a, b)
    assert len(ra) == len(rb) == 2
    assert ra[1] == pytest.approx(math.log(103 / 101))  # across the gap


def test_beta_hedge_is_opposite_and_sized_by_dollar_beta():
    assert hedge_math.beta_hedge(10, 270, 0.6, 635) == -3  # 0.6 x $2,700 / $635 = 2.55
    assert hedge_math.beta_hedge(-5, 345, 2.1, 635) == 6
    assert hedge_math.commission(3) == 1.0 and hedge_math.commission(400) == 2.0


def _service(monkeypatch, series):
    calls = []

    async def history(symbol, bar_size, duration, use_rth, *a, **k):
        calls.append(symbol)
        return series[symbol]

    monkeypatch.setattr(hedge_mod.market_service, "get_history", history)
    return hedge_mod.HedgeService(), calls


def test_suggest_prices_a_stop_and_a_market_hedge(monkeypatch):
    rng = random.Random(7)
    market = [rng.gauss(0, 0.01) for _ in range(260)]
    stock = [m + rng.gauss(0, 0.005) for m in market]
    series = {
        "AAA": _bars(_walk(stock, 50.0), spread=0.5),
        "VOO": _bars(_walk(market, 600.0)),
        "IYW": _bars(_walk([rng.gauss(0, 0.01) for _ in range(260)], 250.0)),
    }
    service, calls = _service(monkeypatch, series)
    out = asyncio.run(service.suggest("AAA", 100, price=50.0))
    stop = out["stop"]
    assert stop["action"] == "SELL" and stop["quantity"] == 100
    assert stop["price"] < 50.0 and stop["max_loss"] == pytest.approx(
        (50.0 - stop["price"]) * 100 + 1.0
    )
    voo = next(h for h in out["hedges"] if h["etf"] == "VOO")
    assert voo["action"] == "SELL" and voo["shares"] < 0
    assert voo["variance_cut"] > 0.7 and voo["var95_hedged"] < out["var95"]
    assert out["best_hedge"] == "VOO"
    # Cached: a second call asks IB for nothing.
    calls.clear()
    asyncio.run(service.suggest("AAA", -100))
    assert calls == []


def test_a_short_gets_a_buy_stop_above_and_a_long_hedge(monkeypatch):
    rng = random.Random(9)
    market = [rng.gauss(0, 0.01) for _ in range(260)]
    series = {
        "AAA": _bars(_walk([1.2 * m for m in market]), spread=1.0),
        "VOO": _bars(_walk(market, 600.0)),
        "IYW": _bars(_walk(market, 250.0)),
    }
    service, _ = _service(monkeypatch, series)
    out = asyncio.run(service.suggest("AAA", -30))
    assert out["stop"]["action"] == "BUY" and out["stop"]["price"] > out["price"]
    assert all(h["shares"] > 0 and h["action"] == "BUY" for h in out["hedges"])


def test_a_hedge_etf_is_not_hedged_with_itself_and_errors_are_reported(monkeypatch):
    series = {"VOO": _bars(_walk([0.001] * 30, 600.0)), "IYW": _bars(_walk([0.001] * 30, 250.0))}
    service, _ = _service(monkeypatch, series)
    out = asyncio.run(service.suggest("VOO", 5))
    assert [h["etf"] for h in out["hedges"]] == ["IYW"]
    assert "too little" in out["hedges"][0]["error"] and out["best_hedge"] is None
    with pytest.raises(BadRequestError):
        asyncio.run(service.suggest("VOO", 0))


def test_hedge_route(monkeypatch):
    seen = {}

    async def suggest(symbol, quantity, price):
        seen.update(symbol=symbol, quantity=quantity, price=price)
        return {"symbol": symbol}

    monkeypatch.setattr(hedge_mod.hedge_service, "suggest", suggest)
    r = api_request("GET", "/positions/hedge/aapl?quantity=-12")
    assert r.status_code == 200 and r.json()["data"] == {"symbol": "AAPL"}
    assert seen == {"symbol": "AAPL", "quantity": -12.0, "price": None}
    assert api_request("GET", "/positions/hedge/AAPL").status_code == 422  # quantity required
