"""The option-regime algo, end to end: the algo drives the real FastAPI app
(in-process ASGI), whose real options routes and service run over a fake IB
that quotes options off Black-Scholes, fills (or doesn't fill) orders and
keeps positions. Only the regime, the chain and the clock gates are stubbed."""

import asyncio
import math
from datetime import timedelta
from types import SimpleNamespace

import httpx
import option_regime_algo as ora
import pytest
from ib_async import Option
from ib_async.order import OrderStatus

import main
from app.core import market_calendar
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection
from app.core.ib.market_data import option_data
from app.core.market import option_math as om
from app.core.market import option_strategies as strategies
from app.services.market.market_service import market_service
from app.services.market.option_service import _years_to, option_service


class Ticker:
    def __init__(self):
        self.bid = self.ask = self.last = self.volume = math.nan
        self.marketDataType = 1
        self.modelGreeks = None


class Trade:
    def __init__(self, contract, order):
        self.contract, self.order, self.log = contract, order, []
        self.serverOrder = None  # TWS's copy, once it echoes the order
        self.orderStatus = SimpleNamespace(
            status="Submitted", filled=0, remaining=order.totalQuantity, avgFillPrice=0.0
        )

    def isDone(self):
        return self.orderStatus.status in OrderStatus.DoneStates


class BrokerIB:
    """Options quoted off Black-Scholes around ``spot``; limit orders fill
    in full at their limit (``fill = False``: they rest until cancelled)."""

    def __init__(self):
        self.spot, self.vol, self.half_spread = 100.0, 0.3, 0.03
        self.fill = True
        self.contracts = {}  # conId -> Option
        self.held = {}  # conId -> signed contracts
        self.all_trades = []

    # market data
    def isConnected(self):
        return True

    def reqMktData(self, contract, ticks, snapshot, regulatory):
        ticker = Ticker()

        def quote():
            t = _years_to(contract.lastTradeDateOrContractMonth, market_calendar.now_ny())
            price = om.bs_price(self.spot, contract.strike, t, self.vol, contract.right)
            g = om.bs_greeks(self.spot, contract.strike, t, self.vol, contract.right)
            ticker.bid = max(0.0, round(price - self.half_spread, 2))
            ticker.ask = round(price + self.half_spread, 2)
            ticker.modelGreeks = SimpleNamespace(impliedVol=self.vol, undPrice=self.spot, **g)

        asyncio.get_running_loop().call_soon(quote)
        return ticker

    def cancelMktData(self, contract):
        pass

    # positions
    def positions(self):
        return [
            SimpleNamespace(account="DU1", contract=self.contracts[c], position=q)
            for c, q in self.held.items()
            if q
        ]

    def portfolio(self):
        return [
            SimpleNamespace(
                account="DU1",
                contract=p.contract,
                position=p.position,
                averageCost=0.0,
                marketPrice=0.0,
                marketValue=0.0,
                unrealizedPNL=0.0,
                realizedPNL=0.0,
            )
            for p in self.positions()
        ]

    # orders
    def placeOrder(self, contract, order):
        order.orderId = len(self.all_trades) + 1
        trade = Trade(contract, order)
        self.all_trades.append(trade)
        if self.fill:
            self.fill_order(trade)
        return trade

    def fill_order(self, trade, units=None):
        order = trade.order
        units = int(order.totalQuantity) if units is None else units
        if trade.contract.secType == "BAG":
            for leg in trade.contract.comboLegs:
                sign = 1 if leg.action == "BUY" else -1
                self.held[leg.conId] = self.held.get(leg.conId, 0) + sign * leg.ratio * units
        else:
            sign = 1 if order.action == "BUY" else -1
            con = trade.contract.conId
            self.held[con] = self.held.get(con, 0) + sign * units
        st = trade.orderStatus
        st.filled, st.remaining = units, order.totalQuantity - units
        st.avgFillPrice = abs(order.lmtPrice)
        st.status = "Filled" if st.remaining == 0 else "Submitted"

    def trades(self):
        return self.all_trades

    def openTrades(self):
        return [t for t in self.all_trades if not t.isDone()]

    async def reqAllOpenOrdersAsync(self):
        return []

    def cancelOrder(self, order):
        trade = next(t for t in self.all_trades if t.order is order)
        if not trade.isDone():
            trade.orderStatus.status = "Cancelled"


EVERY_STRUCTURE = (
    "bull_put_spread,bear_call_spread,bull_call_spread,bear_put_spread,iron_condor,"
    "long_call,long_put,long_straddle,long_strangle"
)
REGIMES = {
    "bullish_rich": {"trend": "uptrend", "volatility": "high", "squeeze": False},
    "bearish": {"trend": "downtrend", "volatility": "normal", "squeeze": False},
    "range_rich": {"trend": "range", "volatility": "high", "squeeze": False},
    "range_cheap": {"trend": "range", "volatility": "low", "squeeze": False},
}


@pytest.fixture
def desk(monkeypatch):
    """A fake broker behind the real app, and a factory for algos on it."""
    ib = BrokerIB()
    ib.regime = {"XYZ": "bullish_rich"}
    ib.live = True
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    monkeypatch.setattr(option_data, "linger", 0.0)
    today = market_calendar.now_ny().date()
    exps = [(today + timedelta(days=d)).strftime("%Y%m%d") for d in (17, 31, 45, 66)]

    async def get_chain(symbol, expiry=None):
        return {
            "symbol": symbol,
            "underlyingConId": 1,
            "tradingClass": symbol,
            "multiplier": "100",
            "expirations": exps,
            "strikes": [70 + 2.5 * i for i in range(25)],
        }

    async def get_regime(symbol):
        regime = {**REGIMES[ib.regime.get(symbol, "bullish_rich")], "vol_rank_source": "iv"}
        return {
            "symbol": symbol,
            **regime,
            "indicators": {"iv": ib.vol, "hv20": 0.25},
            "recommendation": strategies.recommend(regime),
        }

    async def get_price(symbol):
        return ib.spot

    async def options(symbol, specs, trading_class="", multiplier="100"):
        out = []
        for e, k, r in specs:
            con_id = hash((symbol, e, float(k), r)) & 0xFFFFFF
            c = ib.contracts.get(con_id)
            if c is None:
                c = Option(symbol, e, float(k), r, "SMART", conId=con_id, multiplier="100")
                c.localSymbol = f"{symbol} {e} {k:g}{r}"
                ib.contracts[con_id] = c
            out.append(c)
        return out

    monkeypatch.setattr(option_service, "get_chain", get_chain)
    monkeypatch.setattr(option_service, "get_regime", get_regime)
    monkeypatch.setattr(market_service, "get_price", get_price)
    monkeypatch.setattr(contracts, "options", options)
    # Penny ticks, like the liquid ETFs the algo trades (the service's
    # fallback ladder is $0.05, which would round both entry attempts alike).
    monkeypatch.setattr(contracts, "option_market_rule", lambda c: 1)
    monkeypatch.setitem(option_service._rule_cache, 1, [(0.0, 0.01)])

    monkeypatch.setattr(ora, "SYMBOLS", ["XYZ"])
    # Every structure it can trade, not only the one it ships with (test_option_regime_narrow.py)
    monkeypatch.setattr(ora, "ALLOWED", set(EVERY_STRUCTURE.split(",")))
    monkeypatch.setattr(ora, "is_rth", lambda now: True)
    monkeypatch.setattr(ora, "SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(ora.OptionRegimeAlgo, "_in_entry_window", lambda self: True)

    def make_algo():
        algo = ora.OptionRegimeAlgo()
        algo.backend.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

        async def data_live():
            return ib.live

        algo.backend.market_data_live = data_live
        return algo

    ib.make_algo = make_algo
    return ib


def run(coro):
    return asyncio.run(coro)


def test_enters_the_regime_strategy_sized_by_risk(desk):
    """Uptrend + rich premium -> a bull put credit spread as one combo order,
    a quarter of the way from the mid to the natural, sized to the budget
    and tagged as this algo's."""
    algo = desk.make_algo()
    run(algo._cycle())  # places and (the fake fills at once) sees nothing yet
    run(algo._cycle())  # picks up the fill

    (trade,) = algo.book.trades
    assert trade.strategy == "bull_put_spread" and trade.status == "open"
    placed = desk.all_trades[0]
    assert placed.contract.secType == "BAG" and placed.order.orderRef == "algo:option_regime"
    assert placed.order.lmtPrice < 0 and trade.entry_net == float(placed.order.lmtPrice)  # a credit
    short = next(leg for leg in trade.legs if leg["action"] == "SELL")
    long_ = next(leg for leg in trade.legs if leg["action"] == "BUY")
    assert long_["strike"] < short["strike"] < 100
    # Sized by max loss: as many units as fit, and one more would not.
    assert 1 <= trade.quantity <= ora.MAX_CONTRACTS
    assert trade.max_loss * trade.quantity <= ora.RISK_PER_TRADE + 15  # fill moved it a little
    width = (short["strike"] - long_["strike"]) * 100
    assert trade.max_loss == pytest.approx(width + trade.entry_net * 100)
    assert algo.book.entries == 1

    # A restart resumes the trade from the book instead of opening another.
    again = desk.make_algo()
    assert [t.describe() for t in again.book.trades] == [trade.describe()]
    run(again._cycle())
    assert len(desk.all_trades) == 1


def _open_trade(desk):
    algo = desk.make_algo()
    run(algo._cycle())
    run(algo._cycle())
    assert algo.book.trades[0].status == "open"
    return algo


def test_profit_target_closes_with_reversed_legs(desk):
    algo = _open_trade(desk)
    entry = algo.book.trades[0]
    desk.spot = 118.0  # the short put is far out of the money: the spread decays
    run(algo._cycle())  # sends the close
    close = desk.all_trades[-1]
    assert close.contract.secType == "BAG" and close.order.lmtPrice > 0  # pays a small debit
    assert {leg.action for leg in close.contract.comboLegs} == {"BUY", "SELL"}
    run(algo._cycle())  # sees the fill

    assert algo.book.trades == [] and not any(desk.held.values())
    fees = 2 * ora.FEE_PER_CONTRACT * 2 * entry.quantity
    expected = -(entry.entry_net + float(close.order.lmtPrice)) * 100 * entry.quantity - fees
    assert algo.book.realized == pytest.approx(expected) and expected > 0


def test_stop_needs_two_marks_and_daily_loss_blocks_entries(desk, monkeypatch):
    algo = _open_trade(desk)
    desk.spot = 88.0  # through both strikes: near max loss
    run(algo._cycle())
    assert algo.book.trades[0].status == "open" and algo.book.trades[0].stop_hits == 1
    run(algo._cycle())
    assert algo.book.trades[0].status == "closing"
    assert "stop" in algo.book.trades[0].exit_reason
    run(algo._cycle())
    assert algo.book.trades == [] and algo.book.realized < 0

    monkeypatch.setattr(ora, "DAILY_LOSS_LIMIT", 50.0)
    orders = len(desk.all_trades)
    desk.spot = 100.0
    run(algo._cycle())
    assert len(desk.all_trades) == orders, "entered after the daily loss limit"


def test_one_bad_mark_does_not_stop_out(desk):
    algo = _open_trade(desk)
    desk.spot = 88.0
    run(algo._cycle())
    desk.spot = 100.0
    run(algo._cycle())
    trade = algo.book.trades[0]
    assert trade.status == "open" and trade.stop_hits == 0


def test_time_exit_and_no_reentry_the_same_day(desk, monkeypatch):
    algo = _open_trade(desk)
    monkeypatch.setattr(ora, "EXIT_DTE", 60)
    run(algo._cycle())
    assert "time exit" in algo.book.trades[0].exit_reason
    run(algo._cycle())
    assert algo.book.trades == [] and algo.book.closed == ["XYZ"]

    monkeypatch.setattr(ora, "EXIT_DTE", 10)
    orders = len(desk.all_trades)
    run(algo._cycle())
    run(desk.make_algo()._cycle())  # nor after a restart
    assert len(desk.all_trades) == orders, "re-entered the day the trade was closed"
    algo.book.roll_day("2099-01-01")
    assert algo.book.closed == [] and algo.book.entries == 0


def test_regime_flip_closes_the_trade(desk):
    algo = _open_trade(desk)
    desk.regime["XYZ"] = "bearish"  # the trend turned against a bullish spread
    run(algo._cycle())
    assert "regime flip" in algo.book.trades[0].exit_reason
    run(algo._cycle())
    assert algo.book.trades == []


def test_unfilled_entry_is_cancelled_then_retried_with_more_concession(desk, monkeypatch):
    desk.fill = False
    algo = desk.make_algo()
    run(algo._cycle())
    first = desk.all_trades[0]
    assert algo.book.trades[0].status == "entering"
    monkeypatch.setattr(ora, "ORDER_TIMEOUT", 0.0)
    run(algo._cycle())  # timed out: cancel
    assert first.orderStatus.status == "Cancelled"
    run(algo._cycle())  # sees the cancel: drops the trade, backs off
    assert algo.book.trades == [] and algo.book.entries == 0
    orders = len(desk.all_trades)
    run(algo._cycle())
    assert len(desk.all_trades) == orders, "retried before the back-off ended"

    algo._retry_at.clear()
    monkeypatch.setattr(ora, "ORDER_TIMEOUT", 120.0)
    run(algo._cycle())
    second = desk.all_trades[-1]
    # Same credit spread, giving up more of the credit than the first attempt.
    assert second.order.lmtPrice > first.order.lmtPrice and second.order.lmtPrice < 0


def test_partial_entry_fill_keeps_only_what_filled(desk, monkeypatch):
    monkeypatch.setattr(ora, "RISK_PER_TRADE", 1500.0)
    monkeypatch.setattr(ora, "MAX_TOTAL_RISK", 3000.0)
    desk.fill = False
    algo = desk.make_algo()
    run(algo._cycle())
    order = desk.all_trades[0]
    assert order.order.totalQuantity >= 3
    desk.fill_order(order, units=2)
    monkeypatch.setattr(ora, "ORDER_TIMEOUT", 0.0)
    run(algo._cycle())  # cancels the rest
    run(algo._cycle())
    trade = algo.book.trades[0]
    assert trade.status == "open" and trade.quantity == 2


def test_gates_block_bad_entries(desk, monkeypatch):
    # Wide option markets: crossing costs too much of the premium.
    desk.half_spread = 0.40
    algo = desk.make_algo()
    run(algo._cycle())
    assert desk.all_trades == [] and algo._retry_at["XYZ"] > 0

    # Market data not live: nothing at all.
    desk.half_spread, desk.live = 0.03, False
    algo = desk.make_algo()
    run(algo._cycle())
    assert desk.all_trades == []

    # A strategy outside the allowed set (range + cheap premium -> calendar).
    desk.live, desk.regime["XYZ"] = True, "range_cheap"
    algo = desk.make_algo()
    run(algo._cycle())
    assert desk.all_trades == []

    # Risk budget below one unit.
    desk.regime["XYZ"] = "bullish_rich"
    monkeypatch.setattr(ora, "RISK_PER_TRADE", 40.0)
    algo = desk.make_algo()
    run(algo._cycle())
    assert desk.all_trades == []


def test_stays_off_underlyings_with_foreign_options(desk):
    (manual,) = run(contracts.options("XYZ", [("20991217", 100.0, "C")]))
    desk.held[manual.conId] = 1
    algo = desk.make_algo()
    run(algo._cycle())
    assert desk.all_trades == []


def test_total_risk_cap_limits_the_second_trade(desk, monkeypatch):
    monkeypatch.setattr(ora, "SYMBOLS", ["XYZ", "ABC"])
    monkeypatch.setattr(ora, "MAX_TOTAL_RISK", ora.RISK_PER_TRADE + 20)
    algo = desk.make_algo()
    for _ in range(4):
        run(algo._cycle())
    assert [t.symbol for t in algo.book.trades] == ["XYZ"]


def test_iron_condor_in_a_rich_range(desk):
    desk.regime["XYZ"] = "range_rich"
    algo = _open_trade(desk)
    trade = algo.book.trades[0]
    assert trade.strategy == "iron_condor" and len(trade.legs) == 4 and trade.bias == "neutral"
    # One delta-picked condor risks more than the budget here: both wings
    # were pulled in until a unit fits.
    put_short, put_long, call_short, call_long = (leg["strike"] for leg in trade.legs)
    assert put_long < put_short < 100 < call_short < call_long
    assert put_short - put_long == call_long - call_short == 2.5
    assert trade.max_loss <= ora.RISK_PER_TRADE + 15
    desk.regime["XYZ"] = "bullish_rich"  # an ordinary uptrend doesn't flip a condor
    run(algo._cycle())
    assert algo.book.trades[0].status == "open"


def test_position_closed_outside_the_algo_is_dropped(desk):
    algo = _open_trade(desk)
    desk.held.clear()
    run(algo._cycle())
    assert algo.book.trades == []


def test_missing_leg_unwinds_the_rest(desk):
    """The long put vanished: the lone short put is bought back rather than
    left naked under a trade sized as a spread."""
    algo = _open_trade(desk)
    trade = algo.book.trades[0]
    long_ = next(leg for leg in trade.legs if leg["action"] == "BUY")
    short = next(leg for leg in trade.legs if leg["action"] == "SELL")
    desk.held[long_["conId"]] = 0
    run(algo._cycle())
    buyback = desk.all_trades[-1]
    assert buyback.contract.conId == short["conId"] and buyback.order.action == "BUY"
    assert algo.book.trades == [] and not any(desk.held.values())


def test_flatten_closes_own_trades_at_the_natural(desk):
    algo = _open_trade(desk)
    run(algo.flatten_owned())
    assert algo.book.trades == [] and not any(desk.held.values())
    close = desk.all_trades[-1]
    assert close.order.lmtPrice > 0  # buys the credit spread back


def test_pricing_helpers():
    legs = [
        {"expiry": "20991217", "strike": 95.0, "right": "P", "action": "SELL", "ratio": 1},
        {"expiry": "20991217", "strike": 90.0, "right": "P", "action": "BUY", "ratio": 1},
    ]
    quoted = [
        {"expiry": "20991217", "strike": 95.0, "right": "P", "bid": 2.0, "ask": 2.2},
        {"expiry": "20991217", "strike": 90.0, "right": "P", "bid": 0.9, "ask": 1.0},
    ]
    mid, natural = ora.net_prices(quoted, legs)
    assert mid == pytest.approx(-1.15) and natural == pytest.approx(-1.0)
    assert ora.limit_between(mid, natural, 0.5) == pytest.approx(-1.075, abs=0.006)
    close_mid, close_natural = ora.net_prices(quoted, ora.reversed_legs(legs))
    assert close_mid == pytest.approx(1.15) and close_natural == pytest.approx(1.3)
    assert ora.limit_between(0.0, 0.0, 1.0) == ora.MIN_TICK
    assert ora.net_prices(quoted[:1], legs) is None


def test_algo_is_registered():
    from app.services.algos.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "option_regime")
    assert entry["script"] == "option_regime_algo.py"


def test_narrowing_steps_along_the_expirations_own_strikes(desk):
    """QQQ 2026-11-30: the chain's strikes are every expiration's union ($1 apart from
    the weeklies) while the Jan monthly lists $5 strikes. Narrowing a 680/630 put spread
    along the union tried widths like 49, 39 ... 1 that Jan doesn't list (no such
    option), never the $5 one that fit the budget, and the algo skipped all day."""
    algo = desk.make_algo()
    expiry = "20270115"
    union = [float(k) for k in range(50, 111)]
    listed = [float(k) for k in range(50, 111, 5)]
    asked = []

    async def option_chain(symbol, expiry_=None):
        return {"strikes": listed if expiry_ == expiry else union}, None

    async def option_price_legs(symbol, legs, quantity):
        strikes = [leg["strike"] for leg in legs]
        asked.append(strikes)
        if any(k not in listed for k in strikes):
            return None, f"{symbol}: no such option(s)"
        width = abs(strikes[0] - strikes[1])
        return {"legs": legs, "risk": {"max_loss": 50.0 * width}}, None  # debit = half the width

    algo.backend.option_chain = option_chain
    algo.backend.option_price_legs = option_price_legs
    legs = [
        {
            "action": "BUY",
            "right": "P",
            "strike": 100.0,
            "expiry": expiry,
            "ratio": 1,
            "delta": -0.6,
        },
        {
            "action": "SELL",
            "right": "P",
            "strike": 60.0,
            "expiry": expiry,
            "ratio": 1,
            "delta": -0.2,
        },
    ]
    priced = {"strategy": "bear_put_spread", "bias": "bearish", "legs": legs}
    fitted = run(algo._narrow("XYZ", priced, 300.0))
    assert fitted is not None and fitted["risk"]["max_loss"] == 250.0
    assert [leg["strike"] for leg in fitted["legs"]] == [100.0, 95.0]
    assert all(k in listed for strikes in asked for k in strikes)  # never an unlisted strike


def test_a_failed_narrowing_says_what_it_tried(desk):
    """12-01 10:01: GLD skipped with 'no narrower version fits' though a $2 spread ($147.50)
    fit the budget when re-run minutes later: the line didn't say what the tries had cost."""
    algo = desk.make_algo()
    expiry = "20270115"
    listed = [float(k) for k in range(90, 111)]

    async def option_chain(symbol, expiry_=None):
        return {"strikes": listed}, None

    async def option_price_legs(symbol, legs, quantity):
        width = abs(legs[0]["strike"] - legs[1]["strike"])
        if width <= 2:
            return None, f"{symbol}: no quotes"
        return {"legs": legs, "risk": {"max_loss": 100.0 * width}}, None

    algo.backend.option_chain = option_chain
    algo.backend.option_price_legs = option_price_legs
    legs = [
        {
            "action": "SELL",
            "right": "C",
            "strike": 100.0,
            "expiry": expiry,
            "ratio": 1,
            "delta": 0.3,
        },
        {
            "action": "BUY",
            "right": "C",
            "strike": 110.0,
            "expiry": expiry,
            "ratio": 1,
            "delta": 0.15,
        },
    ]
    priced = {"strategy": "bear_call_spread", "bias": "bearish", "legs": legs}
    assert run(algo._narrow("XYZ", priced, 250.0)) is None
    assert algo._narrow_note.startswith("tried 5 wide $500")  # the middle one of nine first
    assert algo._narrow_note.endswith("1 wide unpriced (XYZ: no quotes)")
    single = {"strategy": "long_put", "legs": legs[:1]}
    assert run(algo._narrow("XYZ", single, 250.0)) is None
    assert algo._narrow_note == "nothing to narrow (no vertical pair)"
