"""The news algo's drift rule end to end: news in the backend's feed, the algo over the real app, orders on a fake
IB. What the unit tests stub (routes, order models, stop-limits, closes) is the real code here."""

import asyncio
from datetime import datetime, timedelta

import httpx
import news_sentiment_algo as ns
import pytest
from ib_async import Stock

import main
from app.core import clock
from app.core.company.news_feed import feed
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection
from app.core.market_calendar import NY
from app.services.company import news_feed_service
from app.services.market import data_feed
from app.services.market.market_service import market_service
from app.services.orders import position_service
from tests.conftest import api_request
from tests.scripts.test_algo_smoke_script import FakeIB
from utils import BackendClient, run_logger
from utils import client as client_module

MONDAY = datetime(2026, 12, 14, tzinfo=NY)


class World:
    def __init__(self, monkeypatch, tmp_path):
        self.ib, self.now, self.price = FakeIB(), MONDAY, 100.0
        world = self

        async def stock(symbol, exchange="SMART"):
            return Stock(symbol, exchange, "USD", conId=7)

        async def quote(symbol):
            p = world.price
            return {
                "symbol": symbol,
                "bid": p - 0.01,
                "ask": p + 0.01,
                "last": p,
                "spread_pct": 0.0002,
                "live": True,
            }

        async def price(symbol):
            return 500.0 if symbol == "SPY" else world.price

        async def history(symbol, bar_size, *args, **kwargs):
            close = 500.0 if symbol == "SPY" else 100.0
            if bar_size != "1 day":
                return [{"date": f"{world.now.date()} 09:59:00-05:00", "close": close}]
            days, day = [], world.now.date()
            while len(days) < 30:
                day -= timedelta(days=1)
                if day.weekday() < 5:
                    days.append(day)
            return [
                {
                    "date": str(d),
                    "open": close,
                    "high": close * 1.01,
                    "low": close * 0.99,
                    "close": close,
                    "volume": 1_000_000,
                }
                for d in reversed(days)
            ]

        async def info(symbol):
            return {"symbol": symbol, "longName": "XYZ CORP"}

        monkeypatch.setattr(contracts, "stock", stock)
        monkeypatch.setattr(market_service, "get_quote", quote)
        monkeypatch.setattr(market_service, "get_price", price)
        monkeypatch.setattr(market_service, "get_history", history)
        monkeypatch.setattr(market_service, "get_contract_info", info)
        monkeypatch.setattr(ib_connection, "ib", self.ib)
        monkeypatch.setattr(ib_connection, "get_ib", lambda: self.ib)
        monkeypatch.setattr(ib_connection, "mode", "paper_trading")
        monkeypatch.setattr(data_feed, "market_data_status", lambda: {"live": True})
        monkeypatch.setattr(data_feed, "schedule_probe", lambda: None)
        monkeypatch.setattr(client_module, "POSITIONS_PAUSE", 0.001)
        monkeypatch.setattr(position_service, "POSITIONS_LAG_S", 0)
        monkeypatch.setattr("utils.fills.EXIT_FILL_PAUSE", 0)
        monkeypatch.setattr(run_logger, "LOG_DIR", str(tmp_path))
        monkeypatch.setattr(ns, "SYMBOLS", ["XYZ"])
        monkeypatch.setattr(ns, "EXCLUDE", set())
        clock.use(lambda: world.now.timestamp())
        feed.clear()

    def news(self, at):
        self.now = at
        feed.add("XYZ", "SEC 8-K", f"id-{at.isoformat()}", "XYZ CORP: financial results", at)

    def run(self, *steps):
        """One algo process: it starts, then looks once at each of ``steps``' (time, price)."""

        async def go():
            algo = ns.DriftNewsAlgo()
            client = BackendClient(lambda line: None, owner="news_sentiment")
            client.http = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            )
            algo.backend = client
            await algo._reconcile()
            for when, price in steps:
                self.now, self.price = when, price
                algo._polled = algo._reread = float("-inf")
                client._data_checked_at = float("-inf")
                await algo._cycle()
            await client.aclose()
            return algo.active

        return asyncio.run(go())

    def working(self):
        return [
            (
                t.order.orderType,
                t.order.action,
                int(t.order.totalQuantity),
                t.order.tif,
                t.order.outsideRth,
            )
            for t in self.ib.openTrades()
        ]


@pytest.fixture
def world(monkeypatch, tmp_path):
    yield World(monkeypatch, tmp_path)
    clock.use(None)
    feed.clear()


@pytest.mark.parametrize("hour", [11, 17, 22], ids=["regular", "after-hours", "overnight"])
def test_bought_in_each_session_with_a_stop_that_survives_a_restart(world, hour):
    world.news(MONDAY.replace(hour=hour))
    active = world.run((MONDAY.replace(hour=hour, minute=15), 104.0))
    shares = active["XYZ"]["shares"]
    stop = ("STP LMT", "SELL", shares, "GTC", True)
    assert world.ib.held == shares > 0 and world.working() == [stop]
    (entry, *_) = [t.order for t in world.ib.sent]
    assert (entry.orderType, entry.outsideRth) == ("LMT", hour != 11)

    again = world.run((MONDAY.replace(hour=hour, minute=30), 104.0))
    assert again["XYZ"]["shares"] == shares and world.working() == [stop]


def test_sold_on_the_third_session_and_nothing_left_working(world):
    world.news(MONDAY.replace(hour=11))
    world.run((MONDAY.replace(hour=11, minute=15), 104.0))
    thursday = MONDAY + timedelta(days=3)
    assert world.run((thursday.replace(hour=15, minute=54), 106.0))
    left = world.run(
        (thursday.replace(hour=15, minute=55), 106.0),
        (thursday.replace(hour=15, minute=56), 106.0),
    )
    assert (left, world.ib.held, world.working()) == ({}, 0, [])


def test_the_dashboard_reads_what_was_decided(world, monkeypatch, tmp_path):
    monkeypatch.setattr(news_feed_service, "DECISIONS", tmp_path / "news_sentiment.decisions.jsonl")
    world.news(MONDAY.replace(hour=11))
    world.run((MONDAY.replace(hour=11, minute=15), 104.0))
    ((row),) = api_request("GET", "/news/decisions").json()["data"]
    (item,) = api_request("GET", "/news/feed").json()["data"]["items"]
    assert (row["symbol"], row["decision"]) == ("XYZ", "bought")
    assert row["news"] == item["time"], "the card matches a decision to its story by this"
