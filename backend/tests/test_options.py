"""Options support: pricing / risk math, trend-regime classification, the
strategy playbook and strike selection, combo order construction against a
fake IB, the API surface, and the algos ignoring option rows."""

import asyncio
import math
from datetime import timedelta

import pytest
from ib_async import Option

from app.core import market_calendar, trend_regime
from app.core import option_math as om
from app.core import option_strategies as strategies
from app.core.contracts import contracts
from app.core.errors import BadRequestError
from app.core.ib_connection import ib_connection
from app.core.market_data import option_data
from app.core.ticks import OPTION_FALLBACK_INCREMENTS, round_to_increments
from app.services.market_service import market_service
from app.services.option_service import _years_to, option_service
from conftest import api_request
from tests.test_services import FakeTrade

# --- option math ---


def test_put_call_parity_and_implied_vol_round_trip():
    s, k, t, vol, r = 100.0, 105.0, 0.25, 0.3, om.RISK_FREE_RATE
    call = om.bs_price(s, k, t, vol, "C")
    put = om.bs_price(s, k, t, vol, "P")
    assert call - put == pytest.approx(s - k * math.exp(-r * t), abs=1e-9)
    assert om.implied_vol(call, s, k, t, "C") == pytest.approx(vol, abs=1e-4)
    g = om.bs_greeks(s, k, t, vol, "P")
    assert -1 < g["delta"] < 0 and g["gamma"] > 0 and g["theta"] < 0 and g["vega"] > 0
    assert om.implied_vol(0.0, s, k, t, "C") is None


def test_bull_call_spread_profile():
    legs = [om.Leg("C", 100, 1, 4.0, 0.1), om.Leg("C", 110, -1, 1.5, 0.1)]
    p = om.risk_profile(legs, spot=100, vol=0.3)
    assert p["kind"] == "debit" and p["net_premium"] == pytest.approx(2.5)
    assert p["max_profit"] == pytest.approx(750.0)  # (10 - 2.5) * 100
    assert p["max_loss"] == pytest.approx(250.0)
    assert p["breakevens"] == [pytest.approx(102.5)]
    assert 0 < p["pop"] < 1


def test_iron_condor_profile_has_two_breakevens():
    legs = [
        om.Leg("P", 90, 1, 0.5, 0.1),
        om.Leg("P", 95, -1, 1.5, 0.1),
        om.Leg("C", 105, -1, 1.5, 0.1),
        om.Leg("C", 110, 1, 0.5, 0.1),
    ]
    p = om.risk_profile(legs, spot=100, vol=0.25)
    assert p["kind"] == "credit"
    assert p["max_profit"] == pytest.approx(200.0)
    assert p["max_loss"] == pytest.approx(300.0)
    assert p["breakevens"] == [pytest.approx(93.0), pytest.approx(107.0)]


def test_unbounded_legs_report_none():
    long_call = om.risk_profile([om.Leg("C", 100, 1, 3.0, 0.1)], spot=100)
    assert long_call["max_profit"] is None and long_call["max_loss"] == pytest.approx(300.0)
    short_call = om.risk_profile([om.Leg("C", 100, -1, 3.0, 0.1)], spot=100)
    assert short_call["max_loss"] is None


def test_calendar_profile_values_back_month():
    front = om.Leg("C", 100, -1, 2.0, 30 / 365, 0.3)
    back = om.Leg("C", 100, 1, 3.4, 60 / 365, 0.3)
    p = om.risk_profile([front, back], spot=100, vol=0.3)
    assert p["kind"] == "debit"
    assert p["max_loss"] == pytest.approx(140.0, rel=0.05)  # ≈ the debit
    assert p["max_profit"] > 0 and len(p["breakevens"]) == 2
    assert p["breakevens"][0] < 100 < p["breakevens"][1]


# --- ticks ---


def test_round_to_increments_ladder_and_credits():
    ladder = [(0.0, 0.01), (3.0, 0.05)]
    assert round_to_increments(2.344, ladder) == 2.34
    assert round_to_increments(3.12, ladder, "up") == 3.15
    assert round_to_increments(3.12, ladder, "down") == 3.10
    # Negative = credit: "up" moves toward zero (less credit, more marketable).
    assert round_to_increments(-1.237, ladder, "up") == -1.23
    assert round_to_increments(-1.237, ladder, "down") == -1.24
    assert round_to_increments(0.001, OPTION_FALLBACK_INCREMENTS, floor_tick=True) == 0.05


# --- trend regime ---


def _bars(closes, spread=0.01):
    return [{"high": c * (1 + spread), "low": c * (1 - spread), "close": c} for c in closes]


def test_classify_strong_uptrend_and_downtrend():
    up = [100 * 1.004**i * (1 + 0.003 * math.sin(i)) for i in range(250)]
    r = trend_regime.classify(_bars(up))
    assert r["trend"] == "strong_uptrend" and r["direction_score"] == 5
    down = [100 * 0.996**i * (1 + 0.003 * math.sin(i)) for i in range(250)]
    assert trend_regime.classify(_bars(down))["trend"] == "strong_downtrend"


def test_classify_range_with_iv_rank():
    flat = [100 + (i % 2) + 0.5 * math.sin(i / 7) for i in range(250)]
    iv = [0.2 + 0.1 * (i % 50) / 50 for i in range(249)] + [0.29]
    r = trend_regime.classify(_bars(flat), iv)
    assert r["trend"] == "range"
    assert r["vol_rank_source"] == "iv" and r["volatility"] == "high"
    assert r["indicators"]["iv_rank"] > 50
    with pytest.raises(ValueError):
        trend_regime.classify(_bars(flat[:30]))


def test_classify_squeeze_after_volatility_compression():
    """Wide daily swings that suddenly go quiet: a range with compressed
    realized vol, which the playbook trades with long premium."""
    closes = [100 + (2.0 if i < 238 else 0.3) * (1 if i % 2 else -1) for i in range(250)]
    r = trend_regime.classify(_bars(closes))
    assert r["trend"] == "range" and r["squeeze"] is True
    assert r["vol_rank_source"] == "hv" and r["volatility"] == "low"
    assert strategies.recommend(r)["strategy"] == "long_straddle"


def test_playbook_maps_regimes_to_strategies():
    def rec(trend, vol, squeeze=False):
        return strategies.recommend({"trend": trend, "volatility": vol, "squeeze": squeeze})[
            "strategy"
        ]

    assert rec("strong_uptrend", "low") == "long_call"
    assert rec("uptrend", "high") == "bull_put_spread"
    assert rec("range", "high") == "iron_condor"
    assert rec("range", "low") == "call_calendar"
    assert rec("range", "low", squeeze=True) == "long_straddle"
    assert rec("downtrend", "normal") == "bear_put_spread"
    assert rec("strong_downtrend", "high") == "bear_call_spread"
    # Every playbook entry names a catalog strategy.
    for by_vol in strategies.PLAYBOOK.values():
        for picks in by_vol.values():
            assert all(p in strategies.STRATEGIES for p in picks)


# --- strike selection ---


def _chain_rows(expiry, spot=100.0, t=0.1, vol=0.3, strikes=None):
    rows = []
    for k in strikes or [80 + 2.5 * i for i in range(17)]:
        for right in ("C", "P"):
            rows.append(
                {
                    "expiry": expiry,
                    "strike": k,
                    "right": right,
                    "delta": om.bs_delta(spot, k, t, vol, right),
                }
            )
    return rows


def test_select_iron_condor_orders_strikes():
    legs = strategies.select_legs(
        strategies.STRATEGIES["iron_condor"], {"front": _chain_rows("20990101")}, 100.0
    )
    sp, lp, sc, lc = (leg["strike"] for leg in legs)
    assert lp < sp < 100 < sc < lc
    assert [leg["action"] for leg in legs] == ["SELL", "BUY", "SELL", "BUY"]


def test_select_separates_spread_on_coarse_grid():
    rows = _chain_rows("20990101", strikes=[90, 100, 110])
    legs = strategies.select_legs(strategies.STRATEGIES["bull_call_spread"], {"front": rows}, 100)
    assert legs[0]["strike"] < legs[1]["strike"]


def test_pick_expiry_and_calendar_back_month():
    today = market_calendar.now_ny().date()
    exps = [(today + timedelta(days=d)).strftime("%Y%m%d") for d in (3, 17, 31, 45, 66)]
    assert strategies.pick_expiry(exps, 30, today) == exps[2]
    assert strategies.pick_expiry(exps, 60, today, after=exps[2]) == exps[4]
    with pytest.raises(ValueError):
        strategies.pick_expiry(exps, 30, today, min_dte=100)


# --- service against a fake IB ---


class FakeOptTicker:
    def __init__(self):
        self.bid = self.ask = self.last = self.volume = math.nan
        self.marketDataType = 1
        self.modelGreeks = None


class FakeOptIB:
    """Quotes every option off Black-Scholes at 30% vol around spot 100."""

    def __init__(self, spot=100.0, vol=0.3):
        self.spot, self.vol = spot, vol
        self.placed = []

    def isConnected(self):
        return True

    def reqMktData(self, contract, ticks, snapshot, regulatory):
        ticker = FakeOptTicker()

        def fill():
            t = _years_to(contract.lastTradeDateOrContractMonth, market_calendar.now_ny())
            price = om.bs_price(self.spot, contract.strike, t, self.vol, contract.right)
            g = om.bs_greeks(self.spot, contract.strike, t, self.vol, contract.right)
            ticker.bid, ticker.ask = max(0.0, round(price - 0.05, 2)), round(price + 0.05, 2)
            ticker.modelGreeks = type(
                "G", (), {"impliedVol": self.vol, "undPrice": self.spot, **g}
            )()

        asyncio.get_running_loop().call_soon(fill)
        return ticker

    def cancelMktData(self, contract):
        pass

    def placeOrder(self, contract, order):
        order.orderId = len(self.placed) + 1
        self.placed.append((contract, order))
        return FakeTrade(contract, order)


@pytest.fixture
def opt_ib(monkeypatch):
    ib = FakeOptIB()
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    monkeypatch.setattr(option_data, "linger", 0.0)
    today = market_calendar.now_ny().date()
    exps = [(today + timedelta(days=d)).strftime("%Y%m%d") for d in (10, 31, 45, 66)]
    chain = {
        "symbol": "XYZ",
        "underlyingConId": 1,
        "tradingClass": "XYZ",
        "multiplier": "100",
        "expirations": exps,
        "strikes": [70 + 2.5 * i for i in range(25)],
    }

    async def get_chain(symbol):
        return chain

    async def get_price(symbol):
        return 100.0

    async def get_regime(symbol):
        return {
            "trend": "uptrend",
            "volatility": "high",
            "squeeze": False,
            "indicators": {"iv": 0.3, "hv20": 0.25},
            "recommendation": strategies.recommend(
                {"trend": "uptrend", "volatility": "high", "squeeze": False}
            ),
        }

    async def options(symbol, specs, trading_class="", multiplier="100"):
        out = []
        for e, k, r in specs:
            con_id = hash((e, float(k), r)) & 0xFFFFFF
            c = Option(symbol, e, float(k), r, "SMART", conId=con_id)
            c.localSymbol = f"{symbol} {e} {k:g}{r}"
            out.append(c)
        return out

    monkeypatch.setattr(option_service, "get_chain", get_chain)
    monkeypatch.setattr(option_service, "get_regime", get_regime)
    monkeypatch.setattr(market_service, "get_price", get_price)
    monkeypatch.setattr(contracts, "options", options)
    monkeypatch.setattr(contracts, "option_market_rule", lambda c: None)
    ib.chain = chain
    return ib


def test_auto_strategy_follows_regime_and_places_credit_combo(opt_ib):
    """uptrend + high IV -> bull put credit spread, sent as one BAG order
    with a negative (credit) limit."""
    result = asyncio.run(option_service.place_strategy("XYZ", "auto", quantity=2))

    assert result["position"]["strategy"] == "bull_put_spread"
    contract, order = opt_ib.placed[0]
    assert contract.secType == "BAG" and len(contract.comboLegs) == 2
    actions = {leg.action for leg in contract.comboLegs}
    assert actions == {"BUY", "SELL"}
    assert order.action == "BUY" and order.totalQuantity == 2
    assert order.lmtPrice < 0 and result["limitPrice"] == order.lmtPrice
    # Short put above the long put; defined risk.
    legs = result["position"]["legs"]
    short = next(leg for leg in legs if leg["action"] == "SELL")
    long_ = next(leg for leg in legs if leg["action"] == "BUY")
    assert long_["strike"] < short["strike"] < 100
    risk = result["position"]["risk"]
    assert risk["kind"] == "credit" and risk["max_loss"] > 0 and risk["max_profit"] > 0
    assert risk["max_loss_total"] == pytest.approx(risk["max_loss"] * 2)


def test_preview_calendar_uses_two_expiries(opt_ib):
    built = asyncio.run(option_service.build_strategy("XYZ", "call_calendar"))
    front, back = built["legs"]
    assert front["strike"] == back["strike"]
    assert front["expiry"] < back["expiry"]
    assert built["risk"]["kind"] == "debit"
    assert opt_ib.placed == []


def test_debit_spread_limit_is_positive(opt_ib):
    e = opt_ib.chain["expirations"][2]
    legs = [
        {"expiry": e, "strike": 95.0, "right": "C", "action": "BUY", "ratio": 1},
        {"expiry": e, "strike": 105.0, "right": "C", "action": "SELL", "ratio": 1},
    ]
    result = asyncio.run(option_service.place_legs_order("XYZ", legs, price_mode="natural"))
    _, order = opt_ib.placed[0]
    assert order.lmtPrice > 0
    assert result["position"]["net_natural"] >= result["position"]["net_mid"]


def test_single_short_put_is_a_plain_sell(opt_ib):
    e = opt_ib.chain["expirations"][1]
    legs = [{"expiry": e, "strike": 90.0, "right": "P", "action": "SELL", "ratio": 1}]
    result = asyncio.run(option_service.place_legs_order("XYZ", legs))
    contract, order = opt_ib.placed[0]
    assert contract.secType == "OPT" and order.action == "SELL" and order.lmtPrice > 0
    assert result["limitPrice"] == -order.lmtPrice  # reported signed: a credit


def test_naked_short_call_refused_and_wrong_sign_limit(opt_ib):
    e = opt_ib.chain["expirations"][1]
    naked = [{"expiry": e, "strike": 105.0, "right": "C", "action": "SELL", "ratio": 1}]
    with pytest.raises(BadRequestError, match="unlimited risk"):
        asyncio.run(option_service.place_legs_order("XYZ", naked))
    debit = [{"expiry": e, "strike": 100.0, "right": "C", "action": "BUY", "ratio": 1}]
    with pytest.raises(BadRequestError, match="wrong sign"):
        asyncio.run(option_service.place_legs_order("XYZ", debit, limit_price=-1.0))
    assert opt_ib.placed == []


# --- API ---


def test_option_routes_are_wired():
    for method, path in [
        ("GET", "/options/strategies"),
        ("GET", "/options/chain/SPY"),
        ("GET", "/options/quotes/SPY"),
        ("GET", "/options/regime/SPY"),
        ("GET", "/options/recommend/SPY"),
        ("GET", "/options/positions"),
    ]:
        assert api_request(method, path).status_code != 404, f"{method} {path}"


def test_option_catalog_and_validation():
    body = api_request("GET", "/options/strategies").json()
    names = {s["name"] for s in body["data"]["strategies"]}
    assert {"iron_condor", "bull_put_spread", "call_calendar"} <= names
    bad = api_request("POST", "/options/strategy/preview", json={"symbol": "SPY", "strategy": "x"})
    assert bad.status_code == 422 and "unknown strategy" in bad.json()["detail"]
    dup_leg = {"expiry": "20991217", "strike": 100, "right": "call", "action": "buy"}
    dup = api_request("POST", "/options/order", json={"symbol": "SPY", "legs": [dup_leg, dup_leg]})
    assert dup.status_code == 422


# --- algos ignore options ---


def test_algo_client_ignores_option_rows(broker):
    """An AAPL option row must not overwrite the AAPL stock position, and a
    combo order on AAPL must not look like one of the algo's stock orders."""
    from algo_common import BackendClient

    broker.positions = {
        "AAPL": {"symbol": "AAPL", "secType": "STK", "position": 10},
        "AAPL 261218C200": {"symbol": "AAPL", "secType": "OPT", "position": -2},
    }
    broker.open_orders = [
        {"orderId": 1, "symbol": "AAPL", "secType": "STK", "status": "Submitted"},
        {"orderId": 2, "symbol": "AAPL", "secType": "BAG", "status": "Submitted"},
    ]
    broker.executions = [
        {"symbol": "AAPL", "secType": "OPT", "shares": 2},
        {"symbol": "AAPL", "secType": "STK", "shares": 10},
    ]
    client = BackendClient(lambda m: None)
    client.http = broker.client()

    async def run():
        return await client.positions(), await client.open_orders(), await client.executions()

    positions, orders, execs = asyncio.run(run())
    assert positions["AAPL"]["position"] == 10
    assert [o["orderId"] for o in orders] == [1]
    assert [e["secType"] for e in execs] == ["STK"]
