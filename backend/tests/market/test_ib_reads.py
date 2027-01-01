"""What the services make of IB's answers: headlines, option chains and quotes, order flow, relative volume,
company facts. The API tests replace these services, so until 2026-12-24 a fault in reading IB's answer
showed only on the live backend (scripts/smoke.py). Here IB is a stand-in that answers in IB's own shapes."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS

import ib_async
import pytest
from ib_async import Option, Stock

from app.core import market_calendar
from app.core.errors import BadRequestError, MarketDataError, NotFoundError, UpstreamTimeoutError
from app.core.ib.contracts import _market_rule, contracts
from app.core.ib.ib_connection import ib_connection
from app.core.market_calendar import NY
from app.services.algos.algo_service import AlgoService
from app.services.company import news_service as news_service_module
from app.services.company.news_service import NewsService
from app.services.market import market_service as market_module
from app.services.market import option_service as option_module
from app.services.market.market_service import MarketService
from app.services.market.option_service import OptionService
from app.services.market.watchlist_service import watchlist_service
from app.services.orders.hedge_service import hedge_service

NOW = datetime(2026, 12, 23, 11, 0, tzinfo=NY)
UTC_NOW = NOW.astimezone(UTC)


class IB:
    """Answers with ``self.answers[method]``; ``asked`` lists what it was asked for."""

    def __init__(self, **answers):
        self.answers, self.asked = answers, []

    def isConnected(self):
        return True

    def __getattr__(self, name):
        if not name.startswith("req"):
            raise AttributeError(name)

        async def request(*args, **kwargs):
            self.asked.append((name, args, kwargs))
            answer = self.answers[name]
            answer = answer(*args, **kwargs) if callable(answer) else answer
            if isinstance(answer, Exception):
                raise answer
            return answer

        return request

    async def qualifyContractsAsync(self, contract):
        contract.conId = {"NOPE": 0}.get(contract.symbol, 265598)
        return [contract]


@pytest.fixture
def ib(monkeypatch):
    ib = IB()
    monkeypatch.setattr(ib_connection, "ib", ib)
    monkeypatch.setattr(contracts, "_cache", {})
    monkeypatch.setattr(contracts, "_options", {})
    monkeypatch.setattr(contracts, "_expiry_strikes", {})
    monkeypatch.setattr(market_calendar, "now_ny", lambda: NOW)
    return ib


# ---- news

BZ, DJ = NS(code="BZ", name="Benzinga"), NS(code="DJ-N", name="Dow Jones")


def headline(at, text, code="DJ-N"):
    return NS(time=at, providerCode=code, articleId=f"{code}${at:%H%M}", headline=text)


def test_a_headline_request_tws_lost_is_asked_another_way(ib):
    """After an outage TWS left one request unanswered for good, but answered the same asked for one more."""

    def lost(con_id, providers, start, end, count):
        if count in lost_counts:
            raise TimeoutError
        return [
            headline(datetime(2026, 12, 23, 14, minute), f"h{minute}") for minute in range(count)
        ]

    lost_counts = {10}
    ib.answers |= {"reqNewsProvidersAsync": [DJ], "reqHistoricalNewsAsync": lost}
    service = NewsService()
    with pytest.raises(UpstreamTimeoutError):
        asyncio.run(service.get_headlines("AAPL", total_results=10))
    rows = asyncio.run(service.get_headlines("AAPL", total_results=10))
    assert ib.asked[-1][1][-1] == 11
    assert [r["headline"] for r in rows] == [f"h{m}" for m in range(10, 0, -1)]  # the newest ten
    lost_counts.add(11)  # a second outage takes that one too
    with pytest.raises(UpstreamTimeoutError):
        asyncio.run(service.get_headlines("AAPL", total_results=10))
    assert len(asyncio.run(service.get_headlines("AAPL", total_results=10))) == 10
    assert ib.asked[-1][1][-1] == 12


def test_headlines_come_newest_first_in_utc_without_ibs_prefix(ib):
    """IB stamps them in UTC without saying so, oldest first, Dow Jones' with its own tags in front."""
    ib.answers |= {
        "reqNewsProvidersAsync": [BZ, DJ],
        "reqHistoricalNewsAsync": [
            headline(datetime(2026, 12, 23, 14, 0), "{A:800015:L:en} Older"),
            headline(datetime(2026, 12, 23, 15, 30, tzinfo=UTC), "Newer {kept}", "BZ"),
        ],
    }
    rows = asyncio.run(
        NewsService().get_headlines("AAPL", total_results=7, start="2026-12-23 16:00:00.0")
    )
    assert [(r["time"], r["headline"]) for r in rows] == [
        ("2026-12-23 15:30:00+00:00", "Newer {kept}"),
        ("2026-12-23 14:00:00+00:00", "Older"),
    ]
    assert rows[0]["articleId"] == "BZ$1530"
    assert ib.asked[-1][1] == (265598, "BZ+DJ-N", "2026-12-23 16:00:00.0", "", 7)


def test_headlines_of_chosen_providers_and_without_any(ib):
    ib.answers |= {"reqNewsProvidersAsync": [], "reqHistoricalNewsAsync": None}
    news = NewsService()
    assert asyncio.run(news.get_headlines("AAPL", provider_codes="BZ")) == []
    assert [name for name, *_ in ib.asked] == [
        "reqHistoricalNewsAsync"
    ]  # the providers weren't needed
    assert asyncio.run(news.get_headlines("AAPL")) == []  # no subscription: nothing to ask for
    assert [name for name, *_ in ib.asked] == ["reqHistoricalNewsAsync", "reqNewsProvidersAsync"]


def test_the_provider_list_is_asked_once_in_a_while(ib, monkeypatch):
    """Asked with every headline request, a news round of 148 stocks held IB's requests back (12-29)."""
    now = [1000.0]
    monkeypatch.setattr(news_service_module.clock, "monotonic", lambda: now[0])
    monkeypatch.setattr(news_service_module, "HEADLINE_GAP_S", 0.0)  # the clock stands still here
    monkeypatch.setattr(ib_connection, "last_order", float("-inf"))
    ib.answers |= {"reqNewsProvidersAsync": [BZ], "reqHistoricalNewsAsync": []}
    news = NewsService()

    def read():
        ib.asked.clear()
        asyncio.run(news.get_headlines("AAPL"))
        return [name for name, *_ in ib.asked].count("reqNewsProvidersAsync")

    assert [read(), read()] == [1, 0]
    now[0] += news_service_module.PROVIDERS_TTL
    assert [read(), read()] == [1, 0]
    second = IB(**ib.answers)  # a new session
    monkeypatch.setattr(ib_connection, "ib", second)
    asyncio.run(news.get_headlines("AAPL"))
    assert second.asked[0][0] == "reqNewsProvidersAsync"


def test_headline_requests_are_spaced_and_wait_after_an_order(ib, monkeypatch):
    now, sent = [1000.0], []

    async def sleep(seconds):
        now[0] += seconds

    def ask(*_args):
        sent.append(round(now[0], 2))
        return []

    monkeypatch.setattr(news_service_module.clock, "monotonic", lambda: now[0])
    monkeypatch.setattr(news_service_module.asyncio, "sleep", sleep)
    monkeypatch.setattr(ib_connection, "last_order", float("-inf"))
    ib.answers |= {"reqNewsProvidersAsync": [BZ], "reqHistoricalNewsAsync": ask}
    news = NewsService()

    async def round_of(count):
        await asyncio.gather(*(news.get_headlines("AAPL") for _ in range(count)))

    asyncio.run(round_of(3))
    assert sent == [1000.0, 1000.2, 1000.4]
    monkeypatch.setattr(ib_connection, "last_order", now[0])  # an order goes out
    asyncio.run(round_of(1))
    assert sent[-1] == 1001.4


def test_a_new_order_is_noted_for_what_can_wait(ib, monkeypatch):
    monkeypatch.setattr(ib_connection, "server_connected", True)
    monkeypatch.setattr(ib_connection, "last_order", float("-inf"))
    before = news_service_module.clock.monotonic()
    ib_connection.order_ib()
    assert ib_connection.last_order >= before


def test_providers_and_an_article(ib):
    ib.answers |= {
        "reqNewsProvidersAsync": [BZ],
        "reqNewsArticleAsync": NS(articleType=0, articleText="<p>Text"),
    }
    news = NewsService()
    assert asyncio.run(news.get_providers()) == [{"code": "BZ", "name": "Benzinga"}]
    assert asyncio.run(news.get_article("BZ", "BZ$1")) == {
        "articleType": 0,
        "articleText": "<p>Text",
    }
    assert ib.asked[-1][1] == ("BZ", "BZ$1")


# ---- contracts


def test_an_unknown_symbol_is_not_found_and_not_remembered(ib):
    for _ in range(2):
        with pytest.raises(NotFoundError, match="Unknown or ambiguous stock symbol: NOPE"):
            asyncio.run(contracts.stock("NOPE"))
    assert contracts._cache == {}


def option(
    strike, right="C", con_id=7, expiry="20270115", rules="110,109", venues="SMART,CBOE", kind="OPT"
):
    contract = Option("AAPL", expiry, strike, right, "CBOE", conId=con_id, tradingClass="AAPL")
    contract.secType = kind
    return NS(contract=contract, marketRuleIds=rules, validExchanges=venues)


def test_options_are_routed_smart_and_an_unlisted_one_is_none(ib):
    known = {
        200.0: [option(200.0, con_id=1)],
        205.0: [],
        210.0: [option(210.0, con_id=2), option(210.0, con_id=3)],
    }
    ib.answers["reqContractDetailsAsync"] = lambda c: known[c.strike]
    specs = [("20270115", 200.0, "C"), ("20270115", 205.0, "C"), ("20270115", 210.0, "C")]
    found = asyncio.run(contracts.options("AAPL", specs, "AAPL"))
    assert [c and (c.conId, c.exchange) for c in found] == [
        (1, "SMART"),
        None,
        None,
    ]  # two matches: neither
    assert contracts.option_market_rule(found[0]) == 110
    asked = len(ib.asked)
    asyncio.run(contracts.options("AAPL", specs[:1], "AAPL"))
    assert len(ib.asked) == asked  # remembered


@pytest.mark.parametrize(
    ("rules", "venues", "rule"),
    [("110,109", "CBOE,SMART", 109), ("110", "CBOE,SMART", None), ("110,109", "CBOE", 110), ("", "SMART", None), ("x", "SMART", None)],
)  # fmt: skip
def test_the_price_steps_of_an_options_exchange(rules, venues, rule):
    assert _market_rule(option(200.0, rules=rules, venues=venues), "SMART") == rule


def test_an_expirys_own_strikes(ib):
    ib.answers["reqContractDetailsAsync"] = [
        option(210.0),
        option(200.0),
        option(0.0),
        option(5.0, kind="WAR"),
    ]
    assert asyncio.run(contracts.expiry_strikes("AAPL", "20270115", "AAPL")) == [200.0, 210.0]


# ---- option chain and quotes


def params(
    exchange="SMART",
    trading_class="AAPL",
    expirations=("20270115", "20261218", "20270219"),
    strikes=(210, 200),
):
    return NS(
        exchange=exchange,
        tradingClass=trading_class,
        multiplier="100",
        expirations=set(expirations),
        strikes=set(strikes),
    )


@pytest.fixture
def desk(ib, monkeypatch):
    """The option service on that IB, with a spot of 201 and quotes that need no line."""
    service = OptionService()

    async def spot(symbol):
        return 201.0, 0.3

    async def snapshot(items, spot, iv):
        return [{"strike": k, "right": r, "expiry": e, "conId": c.conId} for (e, k, r), c in items]

    monkeypatch.setattr(service, "_spot_and_iv", spot)
    monkeypatch.setattr(service, "_snapshot", snapshot)
    grid = [180.0, 190.0, 200.0, 210.0, 220.0]
    ib.answers |= {
        "reqSecDefOptParamsAsync": [params("CBOE"), params(trading_class="2AAPL", expirations=[f"202701{d}" for d in (15, 16, 17, 18)]), params(strikes=grid)],
        "reqContractDetailsAsync": lambda c: [option(k, c.right, con_id=int(k)) for k in ([c.strike] if c.strike else grid)],
    }  # fmt: skip
    return service


def test_the_chain_is_the_symbols_own_class_without_past_expirations(ib, desk):
    chain = asyncio.run(desk.get_chain("AAPL"))
    assert chain["tradingClass"] == "AAPL" and chain["expirations"] == ["20270115", "20270219"]
    assert (
        chain["strikes"] == [180.0, 190.0, 200.0, 210.0, 220.0]
        and chain["underlyingConId"] == 265598
    )
    asyncio.run(desk.get_chain("AAPL"))
    assert [n for n, *_ in ib.asked].count("reqSecDefOptParamsAsync") == 1  # kept for an hour


def test_a_chain_of_another_class_and_a_stock_without_options(ib, desk):
    ib.answers["reqSecDefOptParamsAsync"] = [
        params(trading_class="1X", expirations=["20270115"]),
        params(trading_class="2X"),
    ]
    assert (
        asyncio.run(desk.get_chain("AAPL"))["tradingClass"] == "2X"
    )  # the one with more expirations
    ib.answers["reqSecDefOptParamsAsync"] = [params("CBOE")]
    with pytest.raises(NotFoundError, match="No listed options for MSFT"):
        asyncio.run(desk.get_chain("MSFT"))


def test_quotes_around_the_price_of_the_expiry_nearest_a_month(desk):
    got = asyncio.run(desk.get_quotes("AAPL", around=1))
    assert (got["expiry"], got["dte"], got["underlying_price"]) == ("20270115", 23, 201.0)
    assert [(r["strike"], r["right"]) for r in got["options"]] == [
        (190.0, "C"), (190.0, "P"), (200.0, "C"), (200.0, "P"), (210.0, "C"), (210.0, "P"),
    ]  # fmt: skip


def test_quotes_of_chosen_strikes_and_what_is_refused(desk, monkeypatch):
    got = asyncio.run(desk.get_quotes("AAPL", "20270219", "P", [210.0, 180.0, 210.0]))
    assert [(r["strike"], r["right"]) for r in got["options"]] == [(180.0, "P"), (210.0, "P")]
    with pytest.raises(BadRequestError, match="AAPL has no 20270116 expiration"):
        asyncio.run(desk.get_quotes("AAPL", "20270116"))
    monkeypatch.setattr(option_module, "MAX_QUOTE_CONTRACTS", 3)
    with pytest.raises(BadRequestError, match="At most 3 contracts"):
        asyncio.run(desk.get_quotes("AAPL", strikes=[180.0, 190.0]))


def test_without_a_strike_list_the_chains_strikes_serve(ib, desk):
    ib.answers["reqContractDetailsAsync"] = UpstreamTimeoutError("slow")
    chain = asyncio.run(desk.get_chain("AAPL"))
    assert asyncio.run(desk._strikes_for(chain, "20270115")) == chain["strikes"]


@pytest.mark.parametrize("iv", ["history", "none"])
def test_a_regime_is_read_with_or_without_implied_volatility(desk, monkeypatch, iv):
    asked = []

    async def history(contract, bar_size, duration, use_rth, what="TRADES"):
        asked.append(what)
        if what != "TRADES":
            if iv == "none":
                raise MarketDataError("no subscription")
            return [{"close": 0.2 + i / 1000} for i in range(250)]
        return [
            {
                "date": f"d{i}",
                "open": 100 + i,
                "high": 101 + i,
                "low": 99 + i,
                "close": 100.5 + i,
                "volume": 1,
            }
            for i in range(250)
        ]

    monkeypatch.setattr(option_module.market_service, "get_contract_history", history)
    regime = asyncio.run(desk.get_regime("AAPL"))
    assert "uptrend" in regime["trend"] and regime["recommendation"]["strategy"]
    assert regime["vol_rank_source"] == ("iv" if iv == "history" else "hv")
    asyncio.run(desk.get_regime("AAPL"))
    assert asked == ["TRADES", "OPTION_IMPLIED_VOLATILITY"]  # kept for ten minutes


def test_a_regime_needs_enough_bars(desk, monkeypatch):
    async def history(*args, **kwargs):
        return [{"date": "d", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}] * 5

    monkeypatch.setattr(option_module.market_service, "get_contract_history", history)
    with pytest.raises(MarketDataError, match=r"^AAPL: "):
        asyncio.run(desk.get_regime("AAPL"))


# ---- order flow, relative volume, company facts


def tick(seconds_ago, price, size, unreported=False):
    return NS(
        time=UTC_NOW - timedelta(seconds=seconds_ago),
        price=price,
        size=size,
        tickAttribLast=NS(unreported=unreported),
    )


@pytest.fixture
def market(ib, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return UTC_NOW if tz else UTC_NOW.replace(tzinfo=None)

    monkeypatch.setattr(market_module, "datetime", Clock)
    monkeypatch.setattr(market_module, "now_ny", lambda: NOW)
    return MarketService()


def test_order_flow_counts_who_crossed_and_leaves_unreported_prints_out(ib, market):
    quotes = [
        NS(time=UTC_NOW - timedelta(seconds=s + 1), priceBid=99.99, priceAsk=100.01)
        for s in (70, 30, 20, 10)
    ]
    trades = [
        tick(70, 100.01, 900),
        tick(30, 100.01, 300),
        tick(20, 99.99, 100),
        tick(10, 100.01, 5000, True),
        tick(5, 0.0, 10),
    ]
    ib.answers["reqHistoricalTicksAsync"] = lambda c, start, end, n, what, useRth: (
        trades if what == "TRADES" else quotes
    )
    flow = asyncio.run(market.get_order_flow("AAPL", 60))
    assert (flow["buy_volume"], flow["sell_volume"], flow["last_trade_age_s"]) == (300, 100, 20.0)
    asyncio.run(market.get_order_flow("AAPL", 60))
    assert len(ib.asked) == 2  # kept for some seconds
    ib.answers["reqHistoricalTicksAsync"] = None  # a closed market: nothing at all
    assert asyncio.run(market.get_order_flow("MSFT", 60, "last"))["last_trade_age_s"] is None


def test_relative_volume_compares_the_same_time_of_day(ib, market):
    def minutes(day, volume, n=90):
        start = datetime(2026, 12, day, 9, 30, tzinfo=NY)
        return [
            NS(date=start + timedelta(minutes=i), open=1, high=1, low=1, close=1, volume=volume)
            for i in range(n)
        ]

    ib.answers["reqHistoricalDataAsync"] = lambda *a, **k: (
        minutes(21, 100, 390) + minutes(22, 100, 390) + minutes(23, 250)
    )
    got = asyncio.run(market.get_relative_volume("AAPL"))
    assert got["rvol"] == pytest.approx(2.5, abs=0.01) and got["use_rth"] is True
    assert ib.asked[-1][2]["useRTH"] is True and ib.asked[-1][2]["whatToShow"] == "TRADES"
    ib.answers["reqHistoricalDataAsync"] = lambda *a, **k: []
    with pytest.raises(MarketDataError, match="Not enough intraday history for MSFT"):
        asyncio.run(market.get_relative_volume("MSFT"))


def test_company_facts_are_asked_once(ib, market):
    detail = NS(
        longName="APPLE INC",
        stockType="COMMON",
        industry="Technology",
        category="",
        subcategory=None,
        contract=NS(primaryExchange="NASDAQ"),
    )
    ib.answers["reqContractDetailsAsync"] = [detail]
    facts = asyncio.run(market.get_contract_info("AAPL"))
    assert facts == {
        "symbol": "AAPL", "conId": 265598, "longName": "APPLE INC", "stockType": "COMMON", "industry": "Technology",
        "category": None, "subcategory": None, "primaryExchange": "NASDAQ",
    }  # fmt: skip
    asyncio.run(market.get_contract_info("AAPL"))
    assert len(ib.asked) == 1
    ib.answers["reqContractDetailsAsync"] = []
    with pytest.raises(MarketDataError, match="No contract details for MSFT"):
        asyncio.run(market.get_contract_info("MSFT"))


# ---- scanner, hedge, what is held


def test_a_scan_that_fails_says_so_and_a_slow_one_stays_a_timeout(ib):
    ib.errorEvent = ib_async.IB().errorEvent
    ib.answers["reqScannerDataAsync"] = RuntimeError("scanner is down")
    with pytest.raises(MarketDataError, match="Scanner request failed: scanner is down"):
        asyncio.run(watchlist_service.get_most_active(5))
    ib.answers["reqScannerDataAsync"] = UpstreamTimeoutError("slow")
    with pytest.raises(UpstreamTimeoutError):
        asyncio.run(watchlist_service.get_most_active(5))
    asked = ib.asked[0][1][0]
    assert (asked.scanCode, asked.numberOfRows) == ("MOST_ACTIVE", 5)


def test_held_stock_adds_up_accounts_and_leaves_options_out(ib):
    row = lambda contract, n: NS(contract=contract, position=n)  # noqa: E731
    ib.positions = lambda: [
        row(Stock("AAPL"), 3), row(Stock("AAPL"), 4), row(Stock("MSFT"), 0), row(Stock("KO"), -2),
        row(Option("AAPL", "20270115", 200, "C"), 1),
    ]  # fmt: skip
    assert AlgoService.held_stock() == {"AAPL": 7.0, "KO": -2.0}


def test_a_hedge_goes_on_without_one_of_the_funds(ib, monkeypatch):
    bars = [
        {
            "date": str(date(2026, 1, 1) + timedelta(days=i)),
            "open": 100,
            "high": 102,
            "low": 98,
            "close": 100 + i % 5,
            "volume": 1,
        }
        for i in range(260)
    ]

    async def daily(symbol):
        if symbol == "IYW":
            raise MarketDataError("no bars for IYW")
        return [] if symbol == "NEW" else bars

    monkeypatch.setattr(hedge_service, "_daily", daily)
    got = asyncio.run(hedge_service.suggest("AAPL", 100, 100.0))
    by = {h["etf"]: h for h in got["hedges"]}
    assert by["VOO"]["shares"] < 0 and by["IYW"]["error"] == "no bars for IYW"
    with pytest.raises(BadRequestError, match="No daily history for NEW"):
        asyncio.run(hedge_service.suggest("NEW", 100, 100.0))
