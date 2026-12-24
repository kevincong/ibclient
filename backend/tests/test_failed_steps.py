"""What an algo does when a step in protecting or closing a position fails: a stop it wants to replace, a trail
IB refuses, an exit that fills only in part. The rule everywhere: the shares still held have a working stop
again, or the next cycle tries again, and nothing is sold twice."""

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from test_algos import FAKE_NOW

import utils.client as client_mod
from conftest import MockBroker


class Refusing(MockBroker):
    """Refuses the next POSTs to the paths in ``refuse``, in that order."""

    def __init__(self):
        super().__init__()
        self.refuse: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and self.refuse and request.url.path == self.refuse[0]:
            self.refuse.pop(0)
            self.requests.append(request)
            return httpx.Response(400, json={"success": False, "detail": "refused"})
        return super().handler(request)

    def sent(self) -> list[tuple]:
        """(path, shares, price) of every order asked for, the refused ones too."""
        out = []
        for r in self.requests:
            if (
                r.method == "POST"
                and r.url.path.startswith("/orders/")
                and "cancel" not in r.url.path
            ):
                body = json.loads(r.content)
                price = (
                    body.get("stop_price")
                    or body.get("trailing_percent")
                    or body.get("limit_price")
                )
                out.append((r.url.path.rsplit("/", 1)[1], body["quantity"], price))
        return out


@pytest.fixture
def broker(monkeypatch):
    monkeypatch.setattr(client_mod, "CANCEL_CONFIRM_SECONDS", 0.05)
    return Refusing()


def hold(broker, algo, symbol, shares, cost, price):
    broker.positions[symbol] = {
        "symbol": symbol, "position": shares, "avgCost": cost, "marketPrice": price,
    }  # fmt: skip
    broker.quotes[symbol] = {
        "symbol": symbol, "bid": price - 0.05, "ask": price + 0.05, "last": price, "spread_pct": 0.0005, "live": True,
    }  # fmt: skip
    algo.backend.ledger.add(symbol, shares - algo.backend.ledger.shares(symbol))
    broker.orders.append(
        {"symbol": symbol, "action": "SELL", "quantity": shares, "_kind": "stop", "orderId": 77}
    )


def do(algo, *steps):
    async def run():
        for step in steps:
            await step()
        await algo.backend.aclose()

    asyncio.run(run())


# ---- ORB: 10 shares at 100, stop 98 (R = 2)


@pytest.fixture
def orb_long(broker, monkeypatch):
    import opening_range_breakout_algo as orb

    monkeypatch.setattr(orb, "now_ny", lambda: FAKE_NOW.replace(hour=11))
    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()
    pos = orb.ActivePosition("META", 10, 100.0, 98.0, FAKE_NOW, hard_stop_id=77)
    algo.active["META"] = pos

    def at(price):
        broker.positions.clear()
        broker.orders.clear()
        hold(broker, algo, "META", 10, 100.0, price)
        return lambda: algo._monitor(broker.positions)

    return algo, pos, at


def test_orb_puts_the_old_stop_back_when_the_break_even_one_is_refused(broker, orb_long):
    algo, pos, at = orb_long
    broker.refuse = ["/orders/stop"]
    do(algo, at(102.2))
    (_, refused, level), (kind, shares, back) = broker.sent()
    assert 100 < level < 102 and refused == 10  # break-even after costs
    assert (kind, shares, back) == ("stop", 10, 98.0)
    assert pos.hard_stop_id and not pos.breakeven_moved  # so the next pass tries again


def test_orb_puts_a_break_even_stop_back_when_the_trail_is_refused(broker, orb_long):
    algo, pos, at = orb_long
    broker.refuse = ["/orders/trailing-stop"]
    do(algo, at(104.5))
    (trail, _, _), (kind, shares, back) = broker.sent()
    assert (trail, kind, shares) == ("trailing-stop", "stop", 10)
    assert 100 < back < 101 and pos.hard_stop_id and not pos.trailing_placed


# ---- VWAP: 10 shares at 100, target 101, stop 97


def vwap_long(broker, monkeypatch):
    import vwap_reversion_algo as vwap

    monkeypatch.setattr(vwap, "now_ny", lambda: FAKE_NOW.replace(hour=11))
    algo = vwap.VwapReversionAlgo()
    algo.backend.http = broker.client()
    hold(broker, algo, "DIA", 10, 100.0, 101.5)
    pos = vwap.ActivePosition("DIA", 10, 100.0, 101.0, 97.0, FAKE_NOW, hard_stop_id=77)
    algo.active["DIA"] = pos
    return algo, pos


def test_vwap_protects_what_a_partly_filled_exit_leaves(broker, monkeypatch):
    algo, pos = vwap_long(broker, monkeypatch)
    broker.fill_qty = 4
    do(algo, lambda: algo._sell_position(pos, "target"))
    assert broker.cancelled[0] == 77  # the old stop ended before anything was sold
    assert broker.sent()[-1] == ("stop", 6, 97.0) and pos.shares == 6 and "DIA" in algo.active


def test_vwap_sells_nothing_while_its_stop_may_still_work(broker, monkeypatch):
    algo, pos = vwap_long(broker, monkeypatch)
    broker.cancel_ends[77] = ("PendingCancel", 0)
    do(algo, lambda: algo._sell_position(pos, "target"))
    assert broker.sent() == [] and pos.hard_stop_id == 77


# ---- news: 10 shares at 200; $3 a share locked arms the trail


@pytest.fixture
def news_long(broker, monkeypatch):
    import news_sentiment_algo as news

    hours = {"now": FAKE_NOW.replace(hour=11)}
    monkeypatch.setattr(news, "now_ny", lambda: hours["now"])
    algo = news.NewsSentimentAlgo()
    algo.backend.http = broker.client()
    pos = news.ActivePosition("JPM", 10, 200.0, FAKE_NOW)
    algo.active["JPM"] = pos

    def at(price, hour=11):
        """One cycle at this price and hour."""
        hours["now"] = FAKE_NOW.replace(hour=hour)
        algo.backend.http = broker.client()
        broker.positions.clear()
        hold(broker, algo, "JPM", 10, 200.0, price)
        do(algo, algo._monitor)

    return algo, pos, at


@pytest.mark.parametrize(("hour", "outside"), [(11, False), (17, True)])
def test_news_sells_at_its_software_stop_in_any_session(broker, news_long, hour, outside):
    """It has no broker stop before the trail is armed."""
    algo, _, at = news_long
    at(200 * (1 - 0.031), hour)
    (sell,) = broker.orders_of("limit", "SELL")
    assert (sell["quantity"], sell["outside_rth"]) == (10, outside) and not algo.active


def test_news_trails_by_hand_after_the_close(broker, news_long):
    """A broker trail doesn't work outside regular hours: it is cancelled, and the floor kept in software."""
    algo, pos, at = news_long
    at(205.0)
    trail = pos.broker_trail_id
    assert pos.profit_locked and trail
    at(204.0, hour=17)  # above the floor of 203
    assert trail in broker.cancelled and pos.broker_trail_id is None
    assert broker.orders_of("limit") == []
    at(202.9, hour=17)
    (sell,) = broker.orders_of("limit", "SELL")
    assert (sell["quantity"], sell["outside_rth"]) == (10, True) and not algo.active


def test_news_sells_when_the_trail_is_refused_and_the_floor_is_gone(broker, news_long):
    algo, pos, at = news_long
    pos.profit_locked, pos.high_water = True, 206.0
    broker.refuse = ["/orders/trailing-stop"]
    at(202.0)
    assert [kind for kind, *_ in broker.sent()] == ["trailing-stop", "limit"] and not algo.active


def test_news_sells_the_rest_of_an_exit_and_waits_for_a_price(broker, news_long):
    """What set off an exit doesn't come twice (a headline, a price that recovers): it goes on until flat."""
    algo, pos, at = news_long
    broker.fill_qty = 4
    at(190.0)
    assert (pos.shares, pos.pending_exit) == (6, "stop-loss")
    broker.fill_qty = None
    broker.quotes.clear()
    broker.positions["JPM"]["marketPrice"] = 199.0  # back above the stop
    algo.backend.http = broker.client()
    do(algo, algo._monitor)
    assert pos.shares == 6 and len(broker.orders_of("limit")) == 1  # no price to sell at
    broker.quotes["JPM"] = {
        "symbol": "JPM",
        "bid": 198.95,
        "ask": 199.05,
        "last": 199.0,
        "live": True,
    }
    algo.backend.http = broker.client()
    do(algo, algo._monitor)
    assert broker.orders_of("limit", "SELL")[-1]["quantity"] == 6 and not algo.active


# ---- order flow: 30 shares at 100


@pytest.mark.parametrize("why", ["time-stop", "eod-flatten", "flatten"])
def test_order_flow_gets_out(broker, monkeypatch, why):
    """An old scalp, the end of the day, Stop & flatten: also while the book can't be read."""
    import order_flow_imbalance_algo as ofi

    said = []
    now = {"at": FAKE_NOW.replace(hour=11)}
    monkeypatch.setattr(ofi, "log", said.append)
    monkeypatch.setattr(ofi, "now_ny", lambda: now["at"])
    algo = ofi.OrderFlowImbalanceAlgo()
    algo.backend.http = broker.client()
    hold(broker, algo, "SOXX", 30, 100.0, 100.05)  # a bid of 100: neither target nor stop
    algo.active["SOXX"] = ofi.Scalp("SOXX", 30, 100.0, now["at"], hard_stop_id=77)
    if why == "time-stop":
        now["at"] += timedelta(seconds=ofi.MAX_HOLD_SECONDS - 1)
        do(algo, lambda: algo._manage("SOXX", None))
        assert broker.orders_of("limit") == []  # not a second early
        now["at"] += timedelta(seconds=1)
        algo.backend.http = broker.client()
        do(algo, lambda: algo._manage("SOXX", None))
    elif why == "eod-flatten":
        now["at"] = FAKE_NOW.replace(hour=15, minute=51)
        do(algo, algo._cycle)
    else:
        do(algo, algo.flatten_owned)
    (sell,) = broker.orders_of("limit", "SELL")
    assert sell["quantity"] == 30 and 77 in broker.cancelled and not algo.active
    assert any(why in line for line in said)
