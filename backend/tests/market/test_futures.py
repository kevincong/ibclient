"""Futures, read only: the roll rule, Globex hours, the contract lookups against a fake IB, and
the /futures routes."""

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from ib_async import Future, Stock

from app.core import market_calendar
from app.core.errors import NotConnectedError, NotFoundError
from app.core.ib.contracts import ContractCache, contracts
from app.core.ib.ib_connection import ib_connection
from app.core.market import futures as fut
from app.services.market.market_service import market_service
from conftest import api_request


def _c(root, local, expiry, con_id=None):
    return fut.FutureContract(
        con_id=con_id or hash(local) % 10**6,
        root=root,
        local_symbol=local,
        expiry=expiry,
        multiplier=5.0,
        min_tick=0.25,
        exchange="CME",
        trading_class=root,
    )


MES = fut.MARKETS["MES"]
MES_CHAIN = [
    _c("MES", "MESZ6", date(2026, 12, 18), 1),
    _c("MES", "MESH7", date(2027, 3, 19), 2),
    _c("MES", "MESM7", date(2027, 6, 18), 3),
]


# --- the roll rule ---


def test_business_days_before_skips_weekends_and_holidays():
    # Mon 2026-12-28 back 2: Thu 12-24 (Fri 12-25 is Christmas, the weekend between)
    assert fut.business_days_before(date(2026, 12, 28), 1) == date(2026, 12, 24)
    assert fut.business_days_before(date(2026, 12, 28), 2) == date(2026, 12, 23)
    assert fut.business_days_before(date(2026, 12, 28), 0) == date(2026, 12, 28)


def test_the_held_contract_moves_to_the_next_on_its_roll_day():
    roll = fut.roll_day(MES, MES_CHAIN[1])
    assert roll == fut.business_days_before(date(2027, 3, 19), 5) == date(2027, 3, 12)
    before = fut.active_contract(MES, MES_CHAIN, roll - timedelta(days=1))
    on = fut.active_contract(MES, MES_CHAIN, roll)
    assert [c.local_symbol for c in before] == ["MESH7", "MESM7"]
    assert [c.local_symbol if c else None for c in on] == ["MESM7", None]


def test_an_expired_or_rolled_chain_holds_nothing():
    assert fut.active_contract(MES, MES_CHAIN, date(2027, 6, 30)) == (None, None)
    assert fut.active_contract(MES, [], date(2027, 1, 4)) == (None, None)


def test_metals_skip_the_months_they_dont_hold_and_roll_before_first_notice():
    gold = fut.MARKETS["MGC"]
    chain = [
        _c("MGC", "MGCF7", date(2027, 1, 27)),  # January: not a held month
        _c("MGC", "MGCG7", date(2027, 2, 24)),
        _c("MGC", "MGCJ7", date(2027, 4, 28)),
    ]
    feb = chain[1]
    # first notice = the last business day of January, 2027-01-29 (a Friday); 3 days before
    assert fut.first_notice(feb) == date(2027, 1, 29)
    assert fut.roll_day(gold, feb) == date(2027, 1, 26)
    hold, nxt = fut.active_contract(gold, chain, date(2027, 1, 4))
    assert (hold.local_symbol, nxt.local_symbol) == ("MGCG7", "MGCJ7")
    hold, _ = fut.active_contract(gold, chain, date(2027, 1, 26))
    assert hold.local_symbol == "MGCJ7"  # rolled well before the February delivery


def test_first_notice_steps_back_over_a_weekend():
    # 2027-05-31 is a Monday (Memorial Day, a holiday): April's last business day is Fri 04-30
    c = _c("SIL", "SILK7", date(2027, 5, 26))
    assert fut.first_notice(c) == date(2027, 4, 30)


def test_a_notice_anchor_never_rolls_after_the_last_trade_date():
    # a physical market whose contract (code H = March) ends in February: rolled before its end
    gold = fut.MARKETS["MGC"]
    early = _c("MGC", "MGCJ7", date(2027, 3, 10))  # April contract, last trade in March
    assert fut.first_notice(early) == date(2027, 3, 31)
    assert fut.roll_day(gold, early) == fut.business_days_before(date(2027, 3, 10), 3)


def test_copper_rolls_on_its_last_trade_date_not_a_month_early():
    copper = fut.MARKETS["MHG"]
    march = _c("MHG", "MHGH7", date(2027, 2, 24))  # as IB lists it
    assert fut.roll_day(copper, march) == date(2027, 2, 19)


def test_contract_month_crosses_the_year_and_falls_back_to_the_expiry():
    assert fut.contract_month(_c("MBT", "MBTF7", date(2026, 12, 29))) == date(2027, 1, 1)
    assert fut.contract_month(_c("MGC", "MGCZ6", date(2026, 12, 29))) == date(2026, 12, 1)
    assert fut.contract_month(_c("MGC", "", date(2026, 12, 29))) == date(2026, 12, 1)


def test_month_code_comes_from_ibs_local_symbol():
    assert _c("MES", "MESH7", date(2027, 3, 19)).month_code == "H"
    assert _c("MES", "", date(2027, 3, 19)).month_code == ""


def test_every_market_has_a_known_delivery_anchor_and_months():
    for m in fut.MARKETS.values():
        assert m.delivery in ("cash", "physical", "check")
        assert m.roll_anchor in ("expiry", "notice")
        assert m.months and set(m.months) <= set(fut.MONTH_CODES)
        if m.delivery == "physical":
            assert m.roll_anchor == "notice", m.root  # never held into delivery
    assert sum(m.core for m in fut.MARKETS.values()) == 9
    assert fut.market("mes") is MES and fut.market("XX") is None


# --- Globex hours ---


@pytest.mark.parametrize(
    "at, is_open",
    [
        ("2027-01-10 17:59", False),  # Sunday before the open
        ("2027-01-10 18:00", True),  # Sunday open
        ("2027-01-13 10:00", True),  # Wednesday morning
        ("2027-01-13 17:30", False),  # daily halt
        ("2027-01-13 18:00", True),  # evening session
        ("2027-01-15 16:59", True),  # Friday afternoon
        ("2027-01-15 17:00", False),  # Friday close
        ("2027-01-15 20:00", False),  # Friday evening
        ("2027-01-16 12:00", False),  # Saturday
        ("2026-12-24 18:30", False),  # the evening before Christmas
        ("2026-12-25 10:00", False),  # Christmas
        ("2026-12-27 18:00", True),  # Sunday into Mon 12-28
        ("2027-01-17 18:00", False),  # Sunday before MLK Monday (an NYSE holiday)
    ],
)
def test_globex_hours(at, is_open):
    assert fut.globex_open(datetime.fromisoformat(at)) is is_open


# --- contract lookups ---


def _details(symbol, local, last, con_id, trading_class=None, multiplier="5", sec="FUT"):
    c = Future(
        symbol,
        lastTradeDateOrContractMonth=last,
        exchange="CME",
        multiplier=multiplier,
        currency="USD",
        localSymbol=local,
        tradingClass=trading_class or symbol,
        conId=con_id,
    )
    c.secType = sec
    return SimpleNamespace(contract=c, minTick=0.25)


class ChainIB:
    def __init__(self, details):
        self.details = details
        self.calls = []

    async def reqContractDetailsAsync(self, contract):
        self.calls.append(contract)
        if contract.conId:
            return [d for d in self.details if d.contract.conId == contract.conId]
        return list(self.details)


def _today(monkeypatch, d):
    monkeypatch.setattr(market_calendar, "now_ny", lambda: datetime(d.year, d.month, d.day, 10, 0))


def test_future_chain_keeps_the_markets_own_class_and_is_asked_once_a_day(monkeypatch):
    ib = ChainIB(
        [
            _details("SI", "SILH7", "20270326", 11, "SIL", "1000"),
            _details("SI", "SIH7", "20270326", 12, "SI", "5000"),  # full-size silver: not ours
            _details("SI", "SILK7", "20270527", 13, "SIL", "1000"),
            _details("SI", "SILX", "202705", 14, "SIL", "1000"),  # a month only: no date
            _details("SI", "SILO", "20270527", 15, "SIL", "1000", sec="FOP"),
        ]
    )
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    _today(monkeypatch, date(2027, 1, 4))
    cache = ContractCache()
    silver = fut.MARKETS["SIL"]
    chain = asyncio.run(cache.future_chain(silver))
    assert [c.local_symbol for c in chain] == ["SILH7", "SILK7"]
    assert chain[0].multiplier == 1000.0 and chain[0].expiry == date(2027, 3, 26)
    asyncio.run(cache.future_chain(silver))
    assert len(ib.calls) == 1  # cached for the day
    req = ib.calls[0]
    assert (req.symbol, req.tradingClass, req.exchange) == ("SI", "SIL", "COMEX")
    _today(monkeypatch, date(2027, 1, 5))
    asyncio.run(cache.future_chain(silver))
    assert len(ib.calls) == 2  # a new day asks again
    # the chain filled the conId cache: no lookup
    assert asyncio.run(cache.future(11)).localSymbol == "SILH7"
    assert len(ib.calls) == 2


def test_an_empty_chain_is_not_cached(monkeypatch):
    ib = ChainIB([])
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    cache = ContractCache()
    assert asyncio.run(cache.future_chain(MES)) == []
    assert asyncio.run(cache.future_chain(MES)) == []
    assert len(ib.calls) == 2


def test_future_by_con_id_asks_ib_once_and_refuses_an_unknown_one(monkeypatch):
    ib = ChainIB([_details("MES", "MESH7", "20270319", 21)])
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    cache = ContractCache()
    assert asyncio.run(cache.future(21)).localSymbol == "MESH7"
    assert asyncio.run(cache.future(21)).localSymbol == "MESH7"
    assert len(ib.calls) == 1
    with pytest.raises(NotFoundError):
        asyncio.run(cache.future(99))


def test_lookups_are_refused_at_once_while_ib_servers_are_unreachable(monkeypatch):
    ib = ChainIB([_details("MES", "MESH7", "20270319", 21)])
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    monkeypatch.setattr(ib_connection, "server_connected", False)
    with pytest.raises(NotConnectedError):
        asyncio.run(ContractCache().future_chain(MES))
    with pytest.raises(NotConnectedError):
        asyncio.run(ContractCache().future(21))
    assert ib.calls == []


# --- the routes ---


@pytest.fixture
def fut_ib(monkeypatch):
    ib = ChainIB(
        [
            _details("MES", "MESZ6", "20261218", 1),
            _details("MES", "MESH7", "20270319", 2),
            _details("MES", "MESM7", "20270618", 3),
        ]
    )
    ib.portfolio = lambda: [
        SimpleNamespace(
            account="DU1",
            contract=_details("MES", "MESH7", "20270319", 2).contract,
            position=2,
            averageCost=37000.0,
            marketPrice=7480.0,
            marketValue=74800.0,
            unrealizedPNL=10.0,
            realizedPNL=0.0,
        ),
        SimpleNamespace(
            account="DU1",
            contract=Stock("SPY", "SMART", "USD", conId=9),
            position=10,
            averageCost=1,
            marketPrice=1,
            marketValue=1,
            unrealizedPNL=0,
            realizedPNL=0,
        ),
    ]
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    monkeypatch.setattr(contracts, "_future_chains", {})
    monkeypatch.setattr(contracts, "_futures", {})
    _today(monkeypatch, date(2027, 1, 4))
    return ib


def test_markets_route_lists_the_table(fut_ib):
    r = api_request("GET", "/futures/markets")
    rows = r.json()["data"]
    assert r.status_code == 200 and len(rows) == len(fut.MARKETS)
    silver = next(x for x in rows if x["root"] == "SIL")
    assert silver["symbol"] == "SI" and silver["roll"] == {"days": 3, "before": "notice"}


def test_chain_and_active_routes(fut_ib):
    r = api_request("GET", "/futures/chain/mes")
    data = r.json()["data"]
    assert r.status_code == 200 and [c["localSymbol"] for c in data["contracts"]] == [
        "MESZ6",
        "MESH7",
        "MESM7",
    ]
    assert data["contracts"][1]["roll_day"] == "2027-03-12"
    r = api_request("GET", "/futures/active/MES")
    data = r.json()["data"]
    assert data["hold"]["localSymbol"] == "MESH7" and data["next"]["localSymbol"] == "MESM7"
    assert data["roll_day"] == "2027-03-12" and data["day"] == "2027-01-04"


def test_unknown_market_is_a_404_and_a_chain_without_holdable_contracts_too(fut_ib, monkeypatch):
    assert api_request("GET", "/futures/chain/XYZ").status_code == 404
    _today(monkeypatch, date(2027, 7, 1))
    assert api_request("GET", "/futures/active/MES").status_code == 404


def test_positions_route_keeps_futures_only(fut_ib):
    rows = api_request("GET", "/futures/positions").json()["data"]
    assert [(p["localSymbol"], p["position"]) for p in rows] == [("MESH7", 2.0)]


def test_history_and_quote_routes(fut_ib, monkeypatch):
    asked = []

    async def history(contract, bar_size, duration, use_rth, what="TRADES", end=""):
        asked.append((contract.localSymbol, bar_size, duration, use_rth))
        return [{"date": "2027-01-04", "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5}]

    async def quote(contract):
        return {"bid": 1.0, "ask": 1.25, "data_type": "none", "live": False}

    monkeypatch.setattr(market_service, "get_contract_history", history)
    monkeypatch.setattr(market_service, "get_contract_quote", quote)
    r = api_request("GET", "/futures/history/2?duration=3 M")
    assert r.status_code == 200 and r.json()["data"]["bars"][0]["close"] == 1.5
    assert asked == [("MESH7", "1 day", "3 M", False)]
    assert api_request("GET", "/futures/history/2?bar_size=2 days").status_code == 400
    assert api_request("GET", "/futures/history/2?duration=forever").status_code == 422
    q = api_request("GET", "/futures/quote/2").json()["data"]
    assert q["localSymbol"] == "MESH7" and q["live"] is False
    assert api_request("GET", "/futures/quote/77").status_code == 404
