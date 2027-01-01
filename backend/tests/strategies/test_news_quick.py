"""NEWS_RULE=quick (research R125): a headline that names the company is bought 15 minutes later, sold at 15:55."""

import asyncio
from datetime import UTC, datetime, timedelta

import news_algo as ns
import pytest

from utils.market_hours import NY

START = datetime(2026, 7, 8, 10, 0, tzinfo=NY)  # a Wednesday


class Desk:
    def __init__(self, broker, monkeypatch):
        self.broker, self.now, self.articles = broker, START, 0
        monkeypatch.setattr(ns, "SYMBOLS", ["DPZ"])
        monkeypatch.setattr(ns, "now_ny", lambda: self.now)
        broker.contracts["DPZ"] = {
            "symbol": "DPZ",
            "stockType": "COMMON",
            "longName": "DOMINO'S PIZZA INC",
            "category": "Retail",
        }
        self.price(100.0)
        self.algo = ns.QuickNewsAlgo()
        self.algo.backend.http = broker.client()

    def price(self, last):
        self.broker.quotes["DPZ"] = {"symbol": "DPZ", "bid": last - 0.01, "ask": last + 0.01, "last": last, "spread_pct": 0.0002}  # fmt: skip
        if "DPZ" in self.broker.positions:
            self.broker.positions["DPZ"]["marketPrice"] = last

    def news(self, text):
        self.articles += 1
        stamp = self.now.astimezone(UTC).isoformat(sep=" ")
        row = {"articleId": str(self.articles), "headline": text, "time": stamp}
        self.broker.news.setdefault("DPZ", []).insert(0, row)

    def at(self, hour, minute):
        self.now = self.now.replace(hour=hour, minute=minute)
        self.algo._last_news_poll = None
        self.algo.backend._data_checked_at = float("-inf")
        asyncio.run(self.algo._cycle())
        return self.algo.active.get("DPZ")


@pytest.fixture
def desk(broker, monkeypatch):
    return Desk(broker, monkeypatch)


def test_bought_fifteen_minutes_after_the_headline_and_sold_before_the_close(desk):
    desk.news("Domino's Pizza beats estimates")
    assert desk.at(10, 0) is None and "DPZ" in desk.algo.waiting
    assert desk.at(10, 14) is None
    pos = desk.at(10, 15)
    assert pos and pos.shares == int(1000 // round(100.01 * 1.001, 2))
    desk.price(110.0)  # past the old rule's $3 lock: no trail here
    assert desk.at(11, 0) is pos and not desk.broker.orders_of("trailing-stop")
    assert desk.at(15, 54) is pos
    assert desk.at(15, 55) is None and not desk.broker.positions


def test_bad_news_before_the_purchase_drops_it(desk):
    desk.news("Domino's Pizza beats estimates")
    desk.at(10, 0)
    desk.now += timedelta(minutes=5)
    desk.news("Domino's Pizza cuts guidance")
    assert desk.at(10, 5) is None and not desk.algo.waiting
    assert desk.at(10, 20) is None and not desk.broker.orders


@pytest.mark.parametrize(
    "text",
    [
        "Pizza chain beats estimates",  # doesn't name the company
        "Domino's Pizza shares soars",  # a price move, not news
        "Domino's Pizza unbeatsable",  # part of a word
    ],
)
def test_headlines_it_ignores(desk, text):
    desk.news(text)
    assert desk.at(10, 0) is None and not desk.algo.waiting


def test_no_purchase_near_the_close(desk):
    desk.now = desk.now.replace(hour=15, minute=14)
    desk.news("DPZ beats estimates")  # the ticker names it too
    desk.at(15, 14)
    assert "DPZ" in desk.algo.waiting
    assert desk.at(15, 30) is None and not desk.algo.waiting
    desk.now = desk.now.replace(hour=15, minute=40)
    desk.news("DPZ raises guidance")
    assert desk.at(15, 40) is None and not desk.algo.waiting


@pytest.mark.parametrize("position", [5, -5])
def test_a_stock_another_owner_holds_is_left_alone(desk, position):
    """It is shared with the scanner algos: whoever holds it first has it, long or short."""
    desk.news("Domino's Pizza beats estimates")
    desk.at(10, 0)
    desk.broker.positions["DPZ"] = {"symbol": "DPZ", "secType": "STK", "position": position, "marketPrice": 100.0, "avgCost": 100.0}  # fmt: skip
    assert desk.at(10, 15) is None and not desk.broker.orders and not desk.algo.waiting


def test_names_and_banks():
    assert ns.company_name("DOMINO'S PIZZA INC") == "DOMINO'S PIZZA"
    assert ns.company_name("KRAFT HEINZ CO/THE") == "KRAFT HEINZ"
    assert ns.quick_score("Acme upgraded by the bank", bank=True) == (0, False)
    assert ns.quick_score("Acme upgraded", bank=False)[0] == 2


def test_the_switch(monkeypatch):
    monkeypatch.setattr(ns, "RULE", "trail")
    assert type(ns.make_algo()) is ns.NewsSentimentAlgo
    monkeypatch.setattr(ns, "RULE", "quick")
    assert type(ns.make_algo()) is ns.QuickNewsAlgo


def test_opposite_news_is_not_the_same_story(desk):
    algo = ns.QuickNewsAlgo()
    s = ns.SYMBOLS[0]
    assert not algo._is_rewrite(s, "Nvidia raises full year guidance", 2)
    assert algo._is_rewrite(s, "Nvidia raises full year guidance again", 2)
    assert not algo._is_rewrite(s, "Nvidia cuts full year guidance", -2)


def test_news_first_seen_long_after_its_stamp_is_not_bought(desk):
    algo = ns.QuickNewsAlgo()
    now = ns.now_ny()
    algo.stamps = {"NVDA": now - timedelta(minutes=45), "AAPL": now - timedelta(minutes=5)}
    for symbol in ("NVDA", "AAPL"):
        algo._may_buy = lambda session: True
        asyncio.run(algo._signal(symbol, "RTH", 2))
    assert list(algo.waiting) == ["AAPL"]


def test_the_stops_are_looked_at_by_time_not_by_stocks_polled(desk, monkeypatch):
    algo = ns.QuickNewsAlgo()
    at, looks = [100.0], []
    monkeypatch.setattr(ns.clock, "monotonic", lambda: at[0])

    async def monitor():
        looks.append(at[0])
        algo._monitored = at[0]

    algo._monitor = monitor

    async def slow_reads():
        for _ in range(6):
            await algo._monitor_if_due()
            at[0] += 15  # a hung TWS: each read waits for its timeout

    asyncio.run(slow_reads())
    assert looks == [100.0, 130.0, 160.0]
