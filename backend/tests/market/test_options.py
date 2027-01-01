"""Options support: pricing / risk math, trend-regime classification, the
strategy playbook and strike selection, combo order construction against a
fake IB, the API surface, and the algos ignoring option rows."""

import asyncio
import math
from datetime import timedelta
from types import SimpleNamespace

import pytest
from ib_async import Option, Stock

from app.core import market_calendar
from app.core.errors import BadRequestError
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection
from app.core.ib.market_data import option_data
from app.core.market import option_math as om
from app.core.market import option_strategies as strategies
from app.core.market import trend_regime
from app.core.orders.price_ticks import OPTION_FALLBACK_INCREMENTS, round_to_increments
from app.services.market.market_service import market_service
from app.services.market.option_service import _years_to, option_service
from conftest import api_request
from tests.orders.test_services import FakeTrade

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
    # Payoff-diagram curve: spans spot and strikes, strikes are exact knots.
    curve = dict(map(tuple, p["curve"]))
    assert min(curve) == pytest.approx(80.0) and max(curve) == pytest.approx(132.0)
    assert curve[100.0] == pytest.approx(-250.0) and curve[110.0] == pytest.approx(750.0)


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


def test_reverse_calendar_and_covered_call_risk():
    """A short call outliving the long one is naked after the front expiry;
    shares cover a short call (stock legs are valued at the spot)."""
    reverse = [om.Leg("C", 100, 1, 2.0, 30 / 365, 0.3), om.Leg("C", 100, -1, 3.4, 60 / 365, 0.3)]
    assert om.risk_profile(reverse, spot=100)["max_loss"] is None
    assert om.uncovered_calls([("C", 1, 0.1), ("C", -1, 0.2)])
    assert not om.uncovered_calls([("C", -1, 0.1), ("C", 1, 0.2)])
    assert not om.uncovered_calls([("S", 1, 0.0), ("C", -1, 0.1)])
    assert om.uncovered_calls([("S", 1, 0.0), ("C", -2, 0.1)])

    covered = [om.Leg("S", 0, 1, 100.0, 0), om.Leg("C", 105, -1, 2.0, 0.1)]
    p = om.risk_profile(covered, spot=100)
    assert p["max_profit"] == pytest.approx(700.0)  # (105 - 100 + 2) * 100
    assert p["max_loss"] == pytest.approx(9800.0)  # shares to zero, less premium
    assert p["breakevens"] == [pytest.approx(98.0)]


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


def test_a_bad_iv_print_is_not_the_current_iv():
    """IB's QQQ implied-vol bar of 2026-11-30: 1.2592 after ~0.2-0.3 all year."""
    flat = [100 + (i % 3) * 0.2 for i in range(120)]
    history = [0.20 + 0.01 * (i % 7) for i in range(250)] + [0.309, 1.2592]
    r = trend_regime.classify(_bars(flat), history)
    ind = r["indicators"]
    assert ind["iv"] == 0.309 and ind["iv_bad_prints"] == 1
    kept, dropped = trend_regime.clean_iv([0.2, 0.21, 0.22, 0.2, 0.21, 0.05, 0.6, 0.25, 0.3, 0.38])
    assert dropped == 2 and 0.05 not in kept and 0.6 not in kept
    assert kept[-1] == 0.38  # a real rise (under 2.5x the recent median) is kept
    assert trend_regime.clean_iv([1.2, 0.3]) == ([1.2, 0.3], 0)  # too little history to judge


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
    holder = strategies.recommend({"trend": "range", "volatility": "high"})["with_shares"]
    assert holder == "covered_call"
    assert strategies.recommend({"trend": "downtrend", "volatility": "low"})["with_shares"] == (
        "protective_put"
    )
    for by_vol in strategies.HOLDER_PLAYBOOK.values():
        assert all(v is None or strategies.STRATEGIES[v].with_shares for v in by_vol.values())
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


def _coarse(strikes, calls, puts):
    """One expiry's rows on a grid so wide that two legs' delta targets meet on one strike."""
    side = lambda right, deltas: [  # noqa: E731
        {"expiry": "20270115", "strike": k, "right": right, "delta": d}
        for k, d in zip(strikes, deltas, strict=True)
    ]
    return {"front": side("C", calls) + side("P", puts)}


@pytest.mark.parametrize(
    ("name", "want"),
    [
        (
            "iron_condor",
            [("SELL", "P", 90), ("BUY", "P", 80), ("SELL", "C", 110), ("BUY", "C", 120)],
        ),
        (
            "iron_butterfly",
            [("SELL", "C", 100), ("SELL", "P", 100), ("BUY", "C", 110), ("BUY", "P", 90)],
        ),
        ("bull_put_spread", [("SELL", "P", 90), ("BUY", "P", 80)]),
        ("bear_call_spread", [("SELL", "C", 110), ("BUY", "C", 120)]),
    ],
)
def test_on_a_coarse_grid_the_wing_moves_out_not_the_short_leg(name, want):
    chains = _coarse(
        [80, 90, 100, 110, 120], [0.99, 0.9, 0.5, 0.12, 0.01], [-0.01, -0.12, -0.5, -0.9, -0.99]
    )
    legs = strategies.select_legs(strategies.STRATEGIES[name], chains, 100.0)
    assert [(leg["action"], leg["right"], leg["strike"]) for leg in legs] == want


def test_a_spread_whose_legs_cannot_be_told_apart_is_refused():
    chains = _coarse([100, 110], [0.5, 0.12], [-0.5, -0.88])
    with pytest.raises(ValueError, match="Strike grid too coarse to build bear_call_spread"):
        strategies.select_legs(strategies.STRATEGIES["bear_call_spread"], chains, 100.0)
    with pytest.raises(ValueError, match="No P option found for leg 1 of long_put"):
        strategies.select_legs(
            strategies.STRATEGIES["long_put"], {"front": chains["front"][:2]}, 100.0
        )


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
        self.held = []  # position rows (contract, position)

    def positions(self):
        return [SimpleNamespace(account="DU1", contract=c, position=q) for c, q in self.held]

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
    # One moment for the whole test: the fake prices options by Black-Scholes at now_ny(), so two
    # previews a few ms apart could round a mid to another cent (seen 12-06: max loss 1221 vs 1224).
    frozen = market_calendar.now_ny()
    monkeypatch.setattr(market_calendar, "now_ny", lambda: frozen)
    today = frozen.date()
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

    async def expiry_strikes(symbol, expiry, trading_class="", multiplier="100"):
        return ib.expiry_grids.get(expiry, [])  # unknown: the chain's union is used

    ib.expiry_grids = {}
    monkeypatch.setattr(contracts, "options", options)
    monkeypatch.setattr(contracts, "expiry_strikes", expiry_strikes)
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
    assert order.lmtPrice < 0 and result["limitPrice"] == float(order.lmtPrice)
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
    assert result["limitPrice"] == -float(order.lmtPrice)  # reported signed: a credit


def test_naked_short_call_refused_and_wrong_sign_limit(opt_ib):
    e = opt_ib.chain["expirations"][1]
    naked = [{"expiry": e, "strike": 105.0, "right": "C", "action": "SELL", "ratio": 1}]
    with pytest.raises(BadRequestError, match="uncovered"):
        asyncio.run(option_service.place_legs_order("XYZ", naked))
    debit = [{"expiry": e, "strike": 100.0, "right": "C", "action": "BUY", "ratio": 1}]
    with pytest.raises(BadRequestError, match="wrong sign"):
        asyncio.run(option_service.place_legs_order("XYZ", debit, limit_price=-1.0))
    assert opt_ib.placed == []


def test_naked_call_refused_even_without_quotes(opt_ib, monkeypatch):
    """The unlimited-risk gate is structural: it must not depend on quotes
    being available to compute a risk profile."""
    monkeypatch.setattr(opt_ib, "reqMktData", lambda *a: FakeOptTicker())
    e = opt_ib.chain["expirations"][1]
    naked = [{"expiry": e, "strike": 105.0, "right": "C", "action": "SELL", "ratio": 1}]
    with pytest.raises(BadRequestError, match="uncovered"):
        asyncio.run(option_service.place_legs_order("XYZ", naked, limit_price=-1.0))
    assert opt_ib.placed == []


def test_reverse_calendar_refused(opt_ib):
    exps = opt_ib.chain["expirations"]
    legs = [
        {"expiry": exps[1], "strike": 100.0, "right": "C", "action": "BUY", "ratio": 1},
        {"expiry": exps[3], "strike": 100.0, "right": "C", "action": "SELL", "ratio": 1},
    ]
    with pytest.raises(BadRequestError, match="uncovered"):
        asyncio.run(option_service.place_legs_order("XYZ", legs))


def test_closing_a_long_straddle_is_allowed(opt_ib):
    """Selling calls you hold is a close, not a naked short."""
    e = opt_ib.chain["expirations"][1]
    call, put = asyncio.run(contracts.options("XYZ", [(e, 100.0, "C"), (e, 100.0, "P")]))
    opt_ib.held = [(call, 2), (put, 2)]
    legs = [
        {"expiry": e, "strike": 100.0, "right": "C", "action": "SELL", "ratio": 1},
        {"expiry": e, "strike": 100.0, "right": "P", "action": "SELL", "ratio": 1},
    ]
    asyncio.run(option_service.place_legs_order("XYZ", legs, quantity=2))
    contract, order = opt_ib.placed[0]
    assert contract.secType == "BAG" and order.lmtPrice < 0  # a credit received


def test_covered_call_needs_shares(opt_ib):
    """A covered call profiles the shares with the short call; placing it
    without the shares is refused, with them it's a plain call sale."""
    built = asyncio.run(option_service.build_strategy("XYZ", "covered_call"))
    assert built["risk"]["max_profit"] is not None and built["risk"]["max_loss"] > 5000
    assert built["position_greeks"]["delta"] > 0  # long stock, short a 0.30-delta call
    assert any("assumes 100 XYZ shares" in w for w in built["warnings"])
    with pytest.raises(BadRequestError, match="uncovered"):
        asyncio.run(option_service.place_strategy("XYZ", "covered_call"))

    opt_ib.held = [(Stock("XYZ", "SMART", "USD", conId=1), 200)]
    result = asyncio.run(option_service.place_strategy("XYZ", "covered_call", quantity=2))
    contract, order = opt_ib.placed[0]
    assert contract.secType == "OPT" and contract.right == "C"
    assert order.action == "SELL" and order.totalQuantity == 2
    assert result["position"]["shares_held"] == 200
    assert not any("assumes" in w for w in result["position"]["warnings"])


def test_cash_secured_put_and_protective_put(opt_ib):
    csp = asyncio.run(option_service.build_strategy("XYZ", "cash_secured_put"))
    (leg,) = csp["legs"]
    assert leg["action"] == "SELL" and leg["right"] == "P" and leg["strike"] < 100
    assert csp["risk"]["max_loss"] == pytest.approx((leg["strike"] - leg["mid"]) * 100, rel=1e-3)
    hedge = asyncio.run(option_service.build_strategy("XYZ", "protective_put"))
    # Shares + put: the loss is capped near (spot - strike + premium) per share.
    (put,) = hedge["legs"]
    assert hedge["risk"]["max_loss"] == pytest.approx(
        (100 - put["strike"] + put["mid"]) * 100, rel=1e-3
    )
    assert hedge["risk"]["max_profit"] is None


def test_protective_call_on_short_shares(opt_ib):
    opt_ib.held = [(Stock("XYZ", "SMART", "USD", conId=1), -100)]
    hedge = asyncio.run(option_service.build_strategy("XYZ", "protective_call"))
    (call,) = hedge["legs"]
    assert call["action"] == "BUY" and call["right"] == "C" and call["strike"] > 100
    # Short shares + call: the loss is capped near (strike - spot + premium);
    # the profit (the stock falling to 0) is bounded too.
    assert hedge["risk"]["max_loss"] == pytest.approx(
        (call["strike"] - 100 + call["mid"]) * 100, rel=1e-3
    )
    assert hedge["position_greeks"]["delta"] < 0
    assert hedge["shares_held"] == -100
    assert not any("assumes" in w for w in hedge["warnings"])
    opt_ib.held = [(Stock("XYZ", "SMART", "USD", conId=1), 100)]
    long_held = asyncio.run(option_service.build_strategy("XYZ", "protective_call"))
    assert any("shares short" in w for w in long_held["warnings"])


def test_max_risk_sizes_quantity(opt_ib):
    one = asyncio.run(option_service.build_strategy("XYZ", "bull_call_spread"))
    per_unit = one["risk"]["max_loss"]
    sized = asyncio.run(
        option_service.build_strategy("XYZ", "bull_call_spread", max_risk=per_unit * 3.5)
    )
    assert sized["quantity"] == 3
    assert sized["risk"]["max_loss_total"] == pytest.approx(per_unit * 3)
    with pytest.raises(BadRequestError, match="below one unit"):
        asyncio.run(option_service.build_strategy("XYZ", "bull_call_spread", max_risk=1.0))


def test_single_leg_ratio_is_a_plain_order(opt_ib):
    e = opt_ib.chain["expirations"][1]
    legs = [{"expiry": e, "strike": 95.0, "right": "P", "action": "BUY", "ratio": 2}]
    result = asyncio.run(option_service.place_legs_order("XYZ", legs, quantity=3))
    contract, order = opt_ib.placed[0]
    assert contract.secType == "OPT" and order.totalQuantity == 6
    assert result["limitPrice"] == pytest.approx(result["position"]["net_mid"] / 2, abs=0.06)


def test_preview_warns_on_wide_markets_and_short_expiry(opt_ib, monkeypatch):
    original = opt_ib.reqMktData

    def wide(contract, *a):
        ticker = original(contract, *a)

        def widen():
            ticker.bid, ticker.ask = 0.5, 1.5

        asyncio.get_running_loop().call_soon(widen)
        return ticker

    monkeypatch.setattr(opt_ib, "reqMktData", wide)
    e = opt_ib.chain["expirations"][0]  # 10 days out: no short-DTE warning
    legs = [{"expiry": e, "strike": 100.0, "right": "C", "action": "BUY", "ratio": 1}]
    priced, _ = asyncio.run(option_service.price_legs("XYZ", legs))
    assert any("wide market" in w for w in priced["warnings"])


def test_regime_failure_is_not_retried_every_call(opt_ib, monkeypatch):
    calls = []

    async def failing_regime(symbol):
        calls.append(symbol)
        raise RuntimeError("no history")

    monkeypatch.setattr(option_service, "get_regime", failing_regime)
    monkeypatch.setattr(option_service, "_regime_failed", {})
    for _ in range(3):
        _, iv = asyncio.run(option_service._spot_and_iv("XYZ"))
    assert calls == ["XYZ"] and iv == pytest.approx(0.35)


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
    from utils import BackendClient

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


def test_calendar_picks_a_strike_both_months_list():
    """Back months often list $5 strikes where the front weekly lists $1:
    the shared strike must exist in both, not just be the front's ATM."""
    front = _chain_rows("20990101", spot=100.6, strikes=[98, 99, 100, 101, 102])
    back = _chain_rows("20990201", spot=100.6, strikes=[95, 100, 105])
    legs = strategies.select_legs(
        strategies.STRATEGIES["call_calendar"], {"front": front, "back": back}, 100.6
    )
    assert [leg["strike"] for leg in legs] == [100, 100]
    assert [leg["expiry"] for leg in legs] == ["20990101", "20990201"]


def test_preview_calendar_on_coarser_back_month(opt_ib, monkeypatch):
    """Spot between the back month's strikes: the front ATM (102.5) isn't
    listed there, so the calendar moves to the nearest shared strike."""
    back = opt_ib.chain["expirations"][3]
    listed = contracts.options

    async def options(symbol, specs, trading_class="", multiplier="100"):
        found = await listed(symbol, specs, trading_class, multiplier)
        return [
            None if e == back and k % 5 else c for (e, k, _), c in zip(specs, found, strict=True)
        ]

    async def get_price(symbol):
        return 102.4

    opt_ib.spot = 102.4
    monkeypatch.setattr(contracts, "options", options)
    monkeypatch.setattr(market_service, "get_price", get_price)

    built = asyncio.run(option_service.build_strategy("XYZ", "call_calendar"))
    front_leg, back_leg = built["legs"]
    assert front_leg["strike"] == back_leg["strike"] == 100.0
    assert back_leg["expiry"] == back


def test_wrong_sign_limit_refused_without_quotes(opt_ib, monkeypatch):
    """With the options market closed there's no mid to compare against;
    the model value still knows a debit spread from a credit."""
    monkeypatch.setattr(opt_ib, "reqMktData", lambda *a: FakeOptTicker())
    e = opt_ib.chain["expirations"][2]
    debit = [
        {"expiry": e, "strike": 95.0, "right": "C", "action": "BUY", "ratio": 1},
        {"expiry": e, "strike": 105.0, "right": "C", "action": "SELL", "ratio": 1},
    ]
    with pytest.raises(BadRequestError, match="wrong sign"):
        asyncio.run(option_service.place_legs_order("XYZ", debit, limit_price=-1.0))
    assert opt_ib.placed == []

    asyncio.run(option_service.place_legs_order("XYZ", debit, limit_price=1.0))
    assert len(opt_ib.placed) == 1


def test_strategy_strikes_come_from_the_expirations_own_grid(opt_ib, monkeypatch):
    """The chain lists the union of every expiration's strikes ($1 apart here)
    while the chosen expiration trades $5 apart. Screened on the union, most
    candidates are contracts that don't exist (live, with skew, an iron
    condor's wing and short then landed on one strike: "Strike grid too
    coarse"). Screened on the expiration's own grid, only listed contracts
    are asked for and all four legs get distinct strikes."""
    opt_ib.chain["strikes"] = [float(k) for k in range(60, 141)]
    coarse = [float(k) for k in range(60, 141, 5)]
    listed = contracts.options
    asked = []

    async def options(symbol, specs, trading_class="", multiplier="100"):
        asked.extend(k for _, k, _ in specs)
        found = await listed(symbol, specs, trading_class, multiplier)
        return [c if k in coarse else None for (_, k, _), c in zip(specs, found, strict=True)]

    monkeypatch.setattr(contracts, "options", options)
    asyncio.run(option_service.build_strategy("XYZ", "iron_condor"))
    assert any(k not in coarse for k in asked)  # the union: misses

    asked.clear()
    opt_ib.expiry_grids = dict.fromkeys(opt_ib.chain["expirations"], coarse)
    built = asyncio.run(option_service.build_strategy("XYZ", "iron_condor"))
    assert asked and all(k in coarse for k in asked)
    strikes = [leg["strike"] for leg in built["legs"]]
    assert len(set(strikes)) == 4
    long_put, short_put, short_call, long_call = sorted(strikes)
    assert long_put < short_put < 100 < short_call < long_call


def test_expiry_strikes_asks_ib_once_and_seeds_the_contract_cache(monkeypatch):
    from app.core.ib.contracts import ContractCache

    calls = []

    class IB:
        async def reqContractDetailsAsync(self, contract):
            calls.append(contract)
            return [
                SimpleNamespace(
                    contract=Option("XYZ", "20991217", k, "C", "CBOE", conId=int(k)),
                    validExchanges="SMART,CBOE",
                    marketRuleIds="32,109",
                )
                for k in (105.0, 95.0, 100.0)
            ]

    monkeypatch.setattr(ib_connection, "get_ib", lambda: IB())
    cache = ContractCache()

    async def go():
        first = await cache.expiry_strikes("XYZ", "20991217", "XYZ")
        second = await cache.expiry_strikes("XYZ", "20991217", "XYZ")
        (call,) = await cache.options("XYZ", [("20991217", 100.0, "C")], "XYZ")
        return first, second, call

    first, second, call = asyncio.run(go())
    assert first == second == [95.0, 100.0, 105.0]
    assert len(calls) == 1 and not calls[0].strike  # one strike-less request, then cached
    assert call.conId == 100 and call.exchange == "SMART"
    assert cache.option_market_rule(call) == 32


def test_option_orders_and_closes_are_refused_while_ib_servers_are_unreachable(opt_ib, monkeypatch):
    from app.core.errors import NotConnectedError
    from app.core.ib.ib_connection import ib_connection

    e = opt_ib.chain["expirations"][1]
    call = asyncio.run(contracts.options("XYZ", [(e, 100.0, "C")]))[0]
    opt_ib.held = [(call, 2)]
    legs = [{"expiry": e, "strike": 100.0, "right": "C", "action": "SELL", "ratio": 1}]
    monkeypatch.setattr(ib_connection, "server_connected", False)
    with pytest.raises(NotConnectedError):
        asyncio.run(option_service.place_legs_order("XYZ", legs, quantity=1))
    with pytest.raises(NotConnectedError):
        asyncio.run(option_service.close_position(call.conId))
    assert opt_ib.placed == []


def test_strikes_are_screened_again_at_the_quoted_iv_when_the_estimate_is_far_off(
    opt_ib, monkeypatch
):
    """QQQ 2026-11-30: IB's implied-vol history read 1.26 while the options quoted
    ~0.27, so a bear put spread's 0.60-delta long put was screened (and bought) 25%
    in the money. A second screen at the quoted IV puts both legs near their targets."""
    opt_ib.chain["strikes"] = [float(k) for k in range(40, 161, 2)]

    async def bad_regime(symbol):
        return {
            "trend": "downtrend",
            "volatility": "high",
            "squeeze": False,
            "indicators": {"iv": 1.26, "hv20": 0.25},
            "recommendation": strategies.recommend(
                {"trend": "downtrend", "volatility": "high", "squeeze": False}
            ),
        }

    monkeypatch.setattr(option_service, "get_regime", bad_regime)
    built = asyncio.run(option_service.build_strategy("XYZ", "bear_put_spread"))
    long_put, short_put = (leg for leg in built["legs"])
    assert long_put["action"] == "BUY" and short_put["action"] == "SELL"
    assert abs(abs(long_put["delta"]) - 0.60) < 0.1
    assert abs(abs(short_put["delta"]) - 0.30) < 0.1
    assert long_put["strike"] > short_put["strike"]


def test_the_chain_for_one_expiry_lists_that_expirations_own_strikes(monkeypatch):
    chain = {"symbol": "XYZ", "tradingClass": "XYZ", "multiplier": "100",
             "expirations": ["20270115"], "strikes": [float(k) for k in range(90, 111)]}  # fmt: skip

    async def base(symbol):
        return chain

    async def strikes_for(c, expiry):
        return [90.0, 95.0, 100.0, 105.0, 110.0]

    monkeypatch.setattr(option_service, "_chain", base)
    monkeypatch.setattr(option_service, "_strikes_for", strikes_for)
    assert asyncio.run(option_service.get_chain("XYZ")) is chain  # the union, as before
    one = asyncio.run(option_service.get_chain("XYZ", "20270115"))
    assert one["strikes"] == [90.0, 95.0, 100.0, 105.0, 110.0] and one["expiry"] == "20270115"
    assert chain["strikes"][1] == 91.0  # the cached union is untouched
    with pytest.raises(BadRequestError, match="no 20261231 expiration"):
        asyncio.run(option_service.get_chain("XYZ", "20261231"))
