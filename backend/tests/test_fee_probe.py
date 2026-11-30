"""scripts/fee_probe.py: its guards, the order legs against a fake client, the fee comparison
and the excluded.json update. No IBKR, no backend."""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fee_probe.py"
spec = importlib.util.spec_from_file_location("fee_probe", SCRIPT)
fp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fp)

HEALTH = {
    "mode": "paper_trading",
    "accounts": ["DU123"],
    "ib_connected": True,
    "ib_server_connected": True,
    "market_data": {"live": True},
    "session": "RTH",
}
Q = {"bid": 40.0, "ask": 40.02, "live": True}


def test_health_guard_refuses_anything_but_a_live_paper_rth_session():
    assert fp.check_health(HEALTH) == []
    for change in (
        {"mode": "live_trading"},
        {"accounts": ["U123"]},
        {"accounts": []},
        {"ib_connected": False},
        {"market_data": {"live": False}},
        {"session": "OVERNIGHT"},
    ):
        assert fp.check_health({**HEALTH, **change}), change


def test_symbol_guard_keeps_the_probe_off_names_others_trade():
    ok = fp.check_symbol("ABC", Q, fp.MAKER_BAND, set(), set(), set())
    assert ok == []
    assert fp.check_symbol("ABC", Q, fp.MAKER_BAND, {"ABC"}, set(), set())  # held
    assert fp.check_symbol("ABC", Q, fp.MAKER_BAND, set(), {"ABC"}, set())  # an algo's
    assert fp.check_symbol("ABC", Q, fp.MAKER_BAND, set(), set(), {"ABC"})  # on the scanner
    assert fp.check_symbol("ABC", {**Q, "live": False}, fp.MAKER_BAND, set(), set(), set())
    assert fp.check_symbol("ABC", None, fp.MAKER_BAND, set(), set(), set())
    assert fp.check_symbol("ABC", Q, fp.TAKER_BAND, set(), set(), set())  # $40 is not < $2.50


def test_algo_symbols_reads_owned_and_pinned_lists():
    algos = [
        {"owned": {"TSLA": 5}, "run_env": {"ORB_SYMBOLS": "AMD,NVDA", "TTR_DEPTH_LINES": "1"}},
        {"owned": {}, "run_env": {"PAIR_SYMBOLS": "XLK:QQQ", "TTR_EXCLUDE": "spy"}},
        {"owned": None, "run_env": None},
    ]
    assert fp.algo_symbols(algos) == {"TSLA", "AMD", "NVDA", "XLK", "QQQ", "SPY"}


class FakeClient:
    """Fills a resting BUY after ``rest_polls`` status reads; marketable orders fill at once."""

    def __init__(self, rest_fill=100, rest_polls=2):
        self.rest_fill, self.rest_polls, self.polls = rest_fill, rest_polls, 0
        self.held: dict[str, float] = {}
        self.orders: list[tuple] = []
        self.cancelled: list[int] = []

    async def quote(self, sym):
        return dict(Q)

    async def place_limit(self, sym, action, shares, price, **flags):
        self.orders.append((sym, action, shares, round(price, 4), flags.get("wait_fill", True)))
        return {"orderId": len(self.orders), "filled": 0}

    async def order_status(self, oid):
        self.polls += 1
        return {
            "filled": self.rest_fill if self.polls >= self.rest_polls else 0,
            "status": "Submitted",
        }

    async def _cancel_remainder(self, oid, filled, avg):
        self.cancelled.append(oid)
        sym = self.orders[oid - 1][0]
        self.held[sym] = self.held.get(sym, 0) + filled
        return filled, avg

    async def fill_limit(self, sym, action, shares, price):
        self.orders.append((sym, action, shares, round(price, 4), True))
        self.held[sym] = self.held.get(sym, 0) + (shares if action == "BUY" else -shares)
        return {"filled": shares}

    async def positions_or_none(self):
        return {s: {"position": v} for s, v in self.held.items() if v}

    async def close_symbol(self, sym):
        self.held[sym] = 0
        return True


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(fp.asyncio, "sleep", lambda s: real(0))


def test_maker_leg_rests_at_the_bid_then_sells_what_filled():
    c = FakeClient(rest_fill=60)
    asyncio.run(fp.maker_leg(c, "ABC", 100, 30, lambda m: None))
    assert c.orders[0] == ("ABC", "BUY", 100, 40.0, False)  # at the bid, not waiting
    assert c.cancelled == [1]  # the unfilled rest is cancelled
    assert c.orders[1][:3] == ("ABC", "SELL", 60) and c.orders[1][3] < Q["bid"]  # marketable
    assert asyncio.run(fp.end_flat(c, ["ABC"], lambda m: None)) == [] and not c.held["ABC"]


def test_maker_leg_with_no_fill_sends_no_sell():
    c = FakeClient(rest_fill=0, rest_polls=10**9)
    asyncio.run(fp.maker_leg(c, "ABC", 100, 0.01, lambda m: None))
    assert [o[1] for o in c.orders] == ["BUY"] and c.cancelled == [1]


def test_taker_leg_round_trips_through_the_touch_and_end_flat_closes_leftovers():
    c = FakeClient()
    asyncio.run(fp.taker_leg(c, "LOW", 100, lambda m: None))
    buy, sell = c.orders
    assert buy[1] == "BUY" and buy[3] > Q["ask"] and sell[1] == "SELL" and sell[3] < Q["bid"]
    c.held["LOW"] = 7  # say the sell came up short
    assert asyncio.run(fp.end_flat(c, ["LOW"], lambda m: None)) == []
    assert c.held["LOW"] == 0


def test_a_position_read_that_lags_the_fills_is_not_closed():
    """11-30: /positions/ still showed +100 T a second after the sell filled; the probe tried
    to close it (404: nothing held) and reported NOT FLAT. A lagging read settles first."""

    class Lagging(FakeClient):
        def __init__(self):
            super().__init__()
            self.reads, self.closed = 0, []

        async def positions_or_none(self):
            self.reads += 1
            return {"T": {"position": 100.0}} if self.reads <= 2 else {}

        async def close_symbol(self, sym):
            self.closed.append(sym)
            return False

    c = Lagging()
    assert asyncio.run(fp.end_flat(c, ["T"], lambda m: None)) == []
    assert c.closed == [] and c.reads == 3


def test_a_position_that_stays_is_closed_and_one_that_cannot_be_is_reported():
    c = FakeClient()
    c.held["ABC"] = 5
    assert asyncio.run(fp.end_flat(c, ["ABC"], lambda m: None)) == [] and not c.held["ABC"]

    class Stuck(FakeClient):
        async def close_symbol(self, sym):
            return False

    s = Stuck()
    s.held["ABC"] = 5
    assert asyncio.run(fp.end_flat(s, ["ABC"], lambda m: None)) == ["ABC"]


def _fill(oid, side, shares, price, liq, commission, eid):
    return {
        "orderId": oid,
        "symbol": "ABC",
        "side": side,
        "shares": shares,
        "price": price,
        "liquidity": liq,
        "commission": commission,
        "execId": eid,
    }


def test_compare_prices_each_order_under_both_plans():
    fills = [
        _fill(1, "BOT", 100, 40.0, "add", 0.2, "e1"),
        _fill(2, "SLD", 60, 39.99, "remove", 0.5, "e2"),
        _fill(2, "SLD", 40, 39.99, "remove", 0.3, "e3"),
    ]
    rows = {r["order"]: r for r in fp.compare(fills)}
    assert rows[1]["liquidity"] == "add" and rows[2]["shares"] == 100
    assert rows[2]["charged"] == pytest.approx(0.8)
    assert rows[1]["fixed"] == pytest.approx(1.0)  # the $1 minimum
    assert rows[1]["tiered"] < rows[2]["tiered"]  # the add rebate


def test_exclusions_are_appended_once(tmp_path):
    path = tmp_path / "excluded.json"
    path.write_text(json.dumps([{"execId": "old", "reason": "x"}]))
    fills = [_fill(1, "BOT", 100, 40.0, "add", 0.2, "e1")]
    assert fp.add_exclusions(str(path), fills, "2026-11-30") == 1
    assert fp.add_exclusions(str(path), fills, "2026-11-30") == 0
    rows = json.loads(path.read_text())
    assert [r["execId"] for r in rows] == ["old", "e1"] and "fee probe" in rows[1]["reason"]
    assert fp.add_exclusions(str(tmp_path / "new" / "excluded.json"), fills, "d") == 1
