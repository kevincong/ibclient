"""NEWS_RULE=drift (research R135 / R137): results or guidance the stock answers with a rise is bought 15 minutes
later, with a GTC stop at the broker, and sold on the third session after."""

import asyncio
import json
from datetime import datetime, timedelta

import news_sentiment_algo as ns
import pytest

from utils import BackendClient
from utils.market_hours import NY

DAYS = [datetime(2026, 7, d, tzinfo=NY) for d in (6, 7, 8, 9, 10, 13)]  # Mon..Fri, Mon
TODAY = DAYS[2]


class Backend:
    """What the drift rule asks of the backend."""

    def __init__(self):
        self.day = TODAY
        self.orders_in_progress = 0
        self.items: list[dict] = []
        self.prices = {"ACME": 104.0, "SPY": 500.0}
        self.volume = 1_000_000
        self.held: dict[str, int] = {}  # this algo's
        self.account: dict[str, int] = {}
        self.entries: list[tuple] = []
        self.closes: list[tuple] = []
        self.protected: list[tuple] = []
        self.cancelled: list = []

    async def news_feed(self, since=0, symbols=None, limit=200):
        new = [i for i in self.items if i["seq"] > since]
        return {"items": new[:limit], "seq": max([since, *(i["seq"] for i in new)])}

    async def history(self, symbol, bar_size, duration, use_rth):  # as the real client's: required
        close = 500.0 if symbol == "SPY" else 100.0
        if bar_size == "1 min":
            return [{"date": f"{self.day.date()} 09:59:00-04:00", "close": close}]
        days, day = [], self.day
        while len(days) < 30:
            day -= timedelta(days=1)
            if day.weekday() < 5:
                days.append(day)
        return [
            {"date": d.date().isoformat(), "high": close * 1.01, "low": close * 0.99, "close": close,
             "volume": self.volume}
            for d in reversed(days)
        ]  # fmt: skip

    async def contract_info(self, symbol):
        return {"longName": "ACME CORP"}

    async def price(self, symbol):
        return self.prices.get(symbol)

    async def quote(self, symbol):
        p = self.prices[symbol]
        return {"bid": p - 0.01, "ask": p + 0.01, "spread_pct": 0.0002}

    async def market_data_live(self):
        return True

    async def size_today(self):
        return 1.0

    async def positions_or_none(self):
        return {s: {"position": n} for s, n in self.account.items() if n}

    async def owned_positions(self):
        return {
            s: {"position": n, "avgCost": 104.0, "marketPrice": self.prices[s]}
            for s, n in self.held.items()
            if n
        }

    owned_positions_answered = owned_positions

    async def fill_limit(self, symbol, action, shares, limit, **flags):
        self.entries.append(
            (symbol, action, shares, limit, flags["outside_rth"], flags["exchange"])
        )
        self.held[symbol] = self.account[symbol] = shares
        return {"filled": shares, "avgFillPrice": limit}

    async def open_orders(self):
        return []

    async def adopt_exit_order(self, symbol, orders):
        return None

    async def protect(self, symbol, shares, level, action="SELL", **kwargs):
        self.protected.append((symbol, shares, level, kwargs))
        return "stop"

    async def stop_failed(self, symbol, side, level, price):
        return price < level

    async def cancel(self, order_id):
        self.cancelled.append(order_id)

    async def exited(self, symbol, shares, *ids):
        return False

    async def close_symbol(self, symbol, shares=None):
        self.closes.append((symbol, shares))
        self.held[symbol] = self.account[symbol] = 0
        return True

    async def executions(self):
        return []


class Desk:
    def __init__(self, monkeypatch):
        self.backend, self.now = Backend(), TODAY.replace(hour=10)
        monkeypatch.setattr(ns, "SYMBOLS", ["ACME"])
        monkeypatch.setattr(ns, "EXCLUDE", {"JPM"})
        monkeypatch.setattr(ns, "now_ny", lambda: self.now)
        self.algo = self.start()

    def start(self):
        algo = ns.DriftNewsAlgo()
        algo.backend = self.backend
        asyncio.run(algo._reconcile())
        return algo

    def news(
        self,
        title="ACME CORP: financial results",
        source="SEC 8-K",
        kind="earnings",
        symbol="ACME",
        at=None,
    ):
        seq = len(self.backend.items) + 1
        at = at or TODAY.replace(hour=7)
        self.backend.items.append(
            {"seq": seq, "symbol": symbol, "source": source, "kind": kind, "title": title,
             "time": at.isoformat(), "same_as": None}
        )  # fmt: skip

    def at(self, hour, minute, day=TODAY):
        self.now = self.backend.day = day
        self.now = day.replace(hour=hour, minute=minute)
        self.algo._polled = self.algo._reread = float("-inf")
        asyncio.run(self.algo._cycle())
        return self.algo.active.get("ACME")


@pytest.fixture
def desk(monkeypatch):
    return Desk(monkeypatch)


def stop_of(limit):
    return round(limit * 0.9, 2)


def test_a_purchase_outside_hours_gets_a_stop_that_works_there(desk):
    desk.news(at=TODAY.replace(hour=4))
    assert desk.at(4, 14) is None
    pos = desk.at(4, 15)
    assert pos and pos["shares"] == int(1000 // round(104.01 * 1.001, 2))
    ((_, action, _, limit, outside, _),) = desk.backend.entries
    assert (action, outside) == ("BUY", True)
    ((_, _, level, kwargs),) = desk.backend.protected
    assert level == stop_of(limit)
    assert kwargs == {"tif": "GTC", "limit_price": round(level * 0.98, 2), "outside_rth": True}


@pytest.mark.parametrize(
    ("hour", "outside"), [(8, True), (11, False), (17, True), (22, True), (2, True)]
)
def test_news_is_bought_fifteen_minutes_later_in_every_session(desk, hour, outside):
    desk.news(at=TODAY.replace(hour=hour))
    assert desk.at(hour, 14) is None
    assert desk.at(hour, 15)
    assert desk.backend.entries[0][4] is outside


def test_news_on_a_shut_market_waits_for_it_to_open():
    saturday = datetime(2026, 7, 11, 12, 0, tzinfo=NY)
    due = ns.first_open(saturday)
    assert ns.market_session(due) != "CLOSED" and due.date() == datetime(2026, 7, 12).date()
    assert ns.first_open(TODAY.replace(hour=2)) == TODAY.replace(hour=2)


def test_a_purchase_in_the_evening_belongs_to_the_next_day(desk):
    desk.news(at=TODAY.replace(hour=22))
    assert desk.at(22, 15)["day"] == DAYS[3].date().isoformat()


def test_overnight_the_price_is_watched_where_no_broker_stop_works(desk):
    desk.news(at=TODAY.replace(hour=22))
    desk.at(22, 15)
    desk.backend.prices["ACME"] = 80.0
    desk.at(23, 0)
    assert desk.backend.closes == [("ACME", 9)]


def test_no_stop_is_put_beside_a_resting_sale(desk):
    desk.news(at=TODAY.replace(hour=17))
    desk.at(17, 15)
    desk.backend.protected.clear()

    async def resting():
        return [{"symbol": "ACME", "action": "SELL", "orderType": "LMT", "orderRef": ns.ORDER_REF}]

    desk.backend.open_orders = resting
    desk.algo._protected = float("-inf")
    desk.at(17, 30)
    assert desk.backend.protected == []


def test_sold_at_1555_on_the_third_session_after_and_not_before(desk):
    desk.news(at=TODAY.replace(hour=10))
    desk.at(10, 15)
    for day in DAYS[3:5]:
        assert desk.at(15, 56, day)
    assert desk.at(15, 54, DAYS[5])
    desk.at(15, 55, DAYS[5])
    assert desk.backend.closes == [("ACME", 9)]


def test_a_restart_keeps_the_position_its_day_and_its_stop(desk):
    desk.news(at=TODAY.replace(hour=10))
    desk.at(10, 15)
    desk.backend.protected.clear()
    desk.algo = desk.start()
    pos = desk.algo.active["ACME"]
    assert pos["day"] == TODAY.date().isoformat()
    assert [p[:3] for p in desk.backend.protected] == [("ACME", 9, pos["stop"])]


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.backend.prices.update(ACME=100.2),  # the market shrugged
        lambda d: d.backend.prices.update(ACME=96.0),  # it fell: long only
        lambda d: d.backend.account.update(ACME=5),  # someone holds it
        lambda d: setattr(d.backend, "volume", 1000),  # too thin
    ],
)
def test_not_bought(desk, change):
    desk.news(at=TODAY.replace(hour=10))
    change(desk)
    assert desk.at(10, 15) is None and not desk.backend.entries


def test_which_news_counts(desk):
    desk.news(kind="management change")
    desk.news(title="Somebody else reports results", source="DJ-N")  # names another company
    desk.news(symbol="JPM")  # another algo's
    desk.news(at=DAYS[0].replace(hour=17))  # two sessions old
    assert desk.at(9, 45) is None and not desk.backend.entries
    desk.news(
        title="ACME raises guidance", source="DJ-N", kind="guidance", at=TODAY.replace(hour=10)
    )
    assert desk.at(10, 15) and len(desk.backend.entries) == 1


def test_news_seen_too_late_is_not_bought_and_nothing_twice(desk):
    desk.news()
    assert desk.at(10, 0) is None
    desk.news(at=TODAY.replace(hour=11))
    desk.at(11, 15)
    desk.at(11, 16)
    assert len(desk.backend.entries) <= 1


def test_the_switch_and_the_paper_settings(monkeypatch):
    from app.services.algos import algo_service

    monkeypatch.setattr(ns, "RULE", "drift")
    assert isinstance(ns.make_algo(), ns.DriftNewsAlgo)
    env = next(a for a in algo_service.ALGOS if a["key"] == "news_sentiment")["run_env"]
    assert (
        env["NEWS_RULE"] == "drift"
        and "SOXL" in env["NEWS_EXCLUDE"]
        and "JPM" not in env["NEWS_EXCLUDE"]
    )
    assert "news_sentiment" not in algo_service.NO_BROKER_STOPS


def test_the_client_reads_the_feed(broker):
    client = BackendClient(log=print, owner="news_sentiment")
    asked = []

    async def get(path, params=None):
        asked.append((path, params))
        return {"success": True, "data": {"items": [], "seq": 3}}

    client.get = get
    assert asyncio.run(client.news_feed(since=2, symbols=["A", "B"], limit=5)) == {
        "items": [],
        "seq": 3,
    }
    assert asked == [("/news/feed", {"since": 2, "symbols": "A,B", "limit": 5})]


# --- when something goes wrong ---


def news_at_ten(desk):
    desk.news(at=TODAY.replace(hour=10))


def set_attr(name, value):
    async def answer(*args, **kwargs):
        return value

    return lambda desk: setattr(desk.backend, name, answer)


@pytest.mark.parametrize(
    "change",
    [
        set_attr("positions_or_none", None),
        set_attr("quote", None),
        set_attr("quote", {"bid": 100.0, "ask": 104.0, "spread_pct": 0.04}),
        set_attr("market_data_live", False),
        set_attr("price", None),
        set_attr("history", None),
    ],
    ids=["positions", "no-quote", "wide-spread", "no-live-data", "no-price", "no-bars"],
)
def test_nothing_is_bought_on_what_cannot_be_read_and_it_asks_again(desk, change):
    good = desk.backend
    news_at_ten(desk)
    change(desk)
    assert desk.at(10, 15) is None and not good.entries
    desk.backend = desk.algo.backend = Backend()
    assert desk.at(10, 16), "still within the five minutes"


def test_the_position_cap_and_a_share_that_costs_too_much(desk, monkeypatch):
    monkeypatch.setattr(ns, "DRIFT_MAX_POSITIONS", 0)
    news_at_ten(desk)
    assert desk.at(10, 15) is None and desk.algo.done["ACME"] == TODAY.date().isoformat()
    desk.algo.done.clear()
    monkeypatch.setattr(ns, "DRIFT_MAX_POSITIONS", 25)
    monkeypatch.setattr(ns, "TARGET_NOTIONAL", 50.0)
    news_at_ten(desk)
    desk.at(10, 16)
    assert not desk.backend.entries


def test_an_entry_that_does_not_fill_is_not_sent_again(desk):
    sent = []

    async def nothing(*args, **flags):
        sent.append(args)
        return {"filled": 0}

    desk.backend.fill_limit = nothing
    news_at_ten(desk)
    assert desk.at(10, 15) is None
    desk.at(10, 16)
    assert len(sent) == 1 and desk.backend.protected == []


def test_a_stop_that_cannot_be_placed_is_tried_again(desk):
    async def refused(symbol, shares, level, action="SELL", **kwargs):
        desk.backend.protected.append((symbol, shares, level, kwargs))
        return None

    desk.backend.protect = refused
    news_at_ten(desk)
    assert desk.at(10, 15)
    desk.at(10, 16)
    assert len(desk.backend.protected) == 2


def test_a_stop_that_filled_is_booked_at_its_fill_not_sold_again(desk, monkeypatch):
    lines = []
    monkeypatch.setattr(ns, "log", lines.append)
    monkeypatch.setattr(ns.fills, "exit_fill", lambda *args: 93.6)
    news_at_ten(desk)
    desk.at(10, 15)
    desk.backend.held.clear()
    desk.backend.account.clear()
    assert desk.at(11, 0) is None and desk.backend.closes == []
    assert any("exited @ 93.60 (fills) pnl=-94.59" in x for x in lines), lines
    assert desk.start().active == {}


def test_closed_while_it_was_stopped_is_forgotten(desk):
    news_at_ten(desk)
    desk.at(10, 15)
    desk.backend.held.clear()
    assert desk.start().active == {}


def test_shares_without_a_saved_entry_are_adopted_with_a_stop(desk):
    desk.backend.held["ACME"] = desk.backend.account["ACME"] = 4
    pos = desk.start().active["ACME"]
    assert (pos["shares"], pos["stop"], pos["day"]) == (4, 93.6, TODAY.date().isoformat())
    assert [p[:3] for p in desk.backend.protected] == [("ACME", 4, 93.6)]


def test_a_broken_state_file_is_not_fatal(desk):
    with open(desk.algo.path, "w") as f:
        f.write("{half")
    assert desk.start().active == {}


def test_flatten_sells_and_a_stopped_algo_puts_the_stop_back(desk):
    news_at_ten(desk)
    pos = desk.at(10, 15)
    desk.backend.protected.clear()
    assert asyncio.run(desk.algo.restore_stops({"ACME": 9, "OTHER": 2}))["OTHER"] is None
    assert [p[:3] for p in desk.backend.protected] == [("ACME", 9, pos["stop"])]
    asyncio.run(desk.algo.flatten_owned())
    assert desk.backend.closes == [("ACME", 9)]


def test_a_broker_stop_that_did_not_fire_is_sold(desk):
    news_at_ten(desk)
    desk.at(10, 15)
    desk.backend.prices["ACME"] = 80.0
    desk.at(11, 0)
    assert desk.backend.closes == [("ACME", 9)]


def test_a_retelling_and_an_unreadable_feed_add_nothing(desk):
    desk.news(at=TODAY.replace(hour=10))
    desk.backend.items[0]["same_as"] = 7
    assert desk.at(10, 15) is None

    async def down(*args, **kwargs):
        return None

    desk.backend.news_feed = down
    assert desk.at(10, 16) is None and not desk.backend.entries


def test_no_stop_is_put_on_shares_just_sold_while_they_still_show(desk):
    news_at_ten(desk)
    desk.at(10, 15)
    desk.backend.protected.clear()

    async def listed_late(symbol, shares=None):  # IB's positions list lags a fill
        desk.backend.closes.append((symbol, shares))
        return True

    desk.backend.close_symbol = listed_late
    desk.at(15, 56, DAYS[5])
    assert desk.backend.closes and desk.backend.protected == []


def test_a_stop_left_behind_by_a_close_by_hand_is_cancelled(desk):
    news_at_ten(desk)
    desk.at(10, 15)

    async def left():
        return [
            {
                "symbol": "ACME",
                "action": "SELL",
                "orderType": "STP LMT",
                "orderRef": ns.ORDER_REF,
                "orderId": 7,
            }
        ]

    desk.backend.open_orders = left
    desk.backend.held.clear()
    desk.backend.account.clear()
    desk.at(11, 0)
    assert desk.backend.cancelled == [7]


def decided(desk):
    with open(desk.algo.notes_path) as f:
        return [(r["symbol"], r["decision"], r["news"][11:16]) for r in map(json.loads, f)]


def test_what_was_done_about_each_story_is_recorded_once(desk):
    news_at_ten(desk)
    desk.at(10, 15)
    assert decided(desk) == [("ACME", "bought", "10:00")]


@pytest.mark.parametrize(
    ("change", "when", "decision"),
    [
        (lambda d: d.backend.prices.update(ACME=100.2), (10, 15), "skipped"),
        (lambda d: None, (12, 0), "missed"),
    ],
)
def test_a_story_not_bought_says_why_and_not_again_after_a_restart(desk, change, when, decision):
    news_at_ten(desk)
    change(desk)
    desk.at(*when)
    desk.algo = desk.start()
    desk.at(when[0], when[1] + 1)
    assert decided(desk) == [("ACME", decision, "10:00")]
