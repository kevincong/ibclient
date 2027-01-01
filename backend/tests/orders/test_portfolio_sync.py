"""/positions while TWS's portfolio stream lags its position list (12-04 23:45: TWS restarted itself,
re-sent the positions and never the portfolio rows; /positions answered [] and a restarted algo
shrank its ownership ledger to nothing)."""

import asyncio
from types import SimpleNamespace

import pytest
from ib_async import Stock

from app.core import clock
from app.core.ib.ib_connection import IBConnection, ib_connection
from app.services.orders import position_service as ps
from conftest import api_request

EFA = Stock("EFA", "SMART", "USD", conId=13002510)
KO = Stock("KO", "SMART", "USD", conId=8894)


class PortfolioIB:
    def __init__(self, held, shown):
        self.held, self.shown = held, shown  # {contract: qty}
        self.resyncs: list[str] = []

    def isConnected(self):
        return True

    def positions(self):
        return [
            SimpleNamespace(account="DU1", contract=c, position=q, avgCost=1.0)
            for c, q in self.held.items()
        ]

    def portfolio(self):
        return [
            SimpleNamespace(
                account="DU1", contract=c, position=q, averageCost=1.0, marketPrice=2.0,
                marketValue=2.0 * q, unrealizedPNL=0.0, realizedPNL=0.0,
            )
            for c, q in self.shown.items()
        ]  # fmt: skip

    async def reqAccountUpdatesAsync(self, account):
        self.resyncs.append(account)
        self.shown = dict(self.held)  # IB re-sends every portfolio row


@pytest.fixture
def clock_at(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(clock, "monotonic", lambda: now[0])
    monkeypatch.setattr(ps, "_missing_since", {}, raising=False)
    monkeypatch.setattr(ps, "_resync_count", 0, raising=False)
    monkeypatch.setattr(ps, "_resync_at", -getattr(ps, "RESYNC_EVERY", 60.0), raising=False)
    return now


def _install(monkeypatch, ib):
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    return ib


def test_positions_refuse_a_portfolio_missing_held_positions(monkeypatch, clock_at):
    _install(monkeypatch, PortfolioIB({EFA: 19, KO: 21}, {}))  # positions back, no portfolio rows
    r = api_request("GET", "/positions/")
    assert r.status_code == 503 and not r.json()["success"]
    assert "EFA, KO" in r.json()["detail"]
    assert api_request("GET", "/account/portfolio").status_code == 503  # same rows, same refusal


def test_a_synced_portfolio_and_a_flat_account_answer_as_before(monkeypatch, clock_at):
    _install(monkeypatch, PortfolioIB({EFA: 19}, {EFA: 19}))
    r = api_request("GET", "/positions/")
    assert r.status_code == 200 and [p["symbol"] for p in r.json()["data"]] == ["EFA"]
    _install(monkeypatch, PortfolioIB({EFA: 0}, {}))  # closed: IB keeps a 0 row in positions()
    assert api_request("GET", "/positions/").json()["data"] == []


def test_the_account_updates_are_re_requested_after_the_grace_and_heal_it(monkeypatch, clock_at):
    ib = _install(monkeypatch, PortfolioIB({EFA: 19}, {}))

    async def read():
        try:
            return ps.portfolio_items()
        except ps.PortfolioNotSyncedError:
            await asyncio.sleep(0)  # let a re-request run
            return None

    assert asyncio.run(read()) is None and ib.resyncs == []  # a fill's ~0.1 s gap: no re-request
    clock_at[0] += ps.RESYNC_AFTER
    assert asyncio.run(read()) is None and ib.resyncs == ["DU1"]
    rows = asyncio.run(read())  # IB re-sent the rows
    assert [r["symbol"] for r in rows] == ["EFA"] and ib.resyncs == ["DU1"]


def test_re_requests_are_spaced(monkeypatch, clock_at):
    ib = _install(monkeypatch, PortfolioIB({EFA: 19}, {}))
    ib.reqAccountUpdatesAsync = _never_heals(ib)

    async def read():
        with pytest.raises(ps.PortfolioNotSyncedError):
            ps.portfolio_items()
        await asyncio.sleep(0)

    asyncio.run(read())
    clock_at[0] += ps.RESYNC_AFTER
    asyncio.run(read())
    clock_at[0] += 1
    asyncio.run(read())  # within RESYNC_EVERY: not again
    clock_at[0] += ps.RESYNC_EVERY
    asyncio.run(read())
    assert ib.resyncs == ["DU1", "DU1"]


def _never_heals(ib):
    async def request(account):
        ib.resyncs.append(account)

    return request


def test_health_reports_the_gap_and_reading_it_re_requests(monkeypatch, clock_at):
    ib = _install(monkeypatch, PortfolioIB({EFA: 19, KO: 21}, {KO: 21}))
    monkeypatch.setattr(IBConnection, "connected", property(lambda self: True))
    monkeypatch.setattr(ib, "managedAccounts", lambda: ["DU1"], raising=False)
    monkeypatch.setattr(ib_connection, "ib", ib)
    first = api_request("GET", "/health").json()["portfolio"]
    assert first == {"synced": False, "missing": ["EFA"], "missing_s": 0.0, "resyncs": 0}
    clock_at[0] += ps.RESYNC_AFTER
    later = api_request("GET", "/health").json()["portfolio"]  # nobody read /positions meanwhile
    assert later["missing_s"] == ps.RESYNC_AFTER and later["resyncs"] == 1 and ib.resyncs == ["DU1"]
    assert api_request("GET", "/health").json()["portfolio"]["synced"] is True  # the rows came back


def test_health_portfolio_is_none_while_disconnected(monkeypatch, clock_at):
    monkeypatch.setattr(IBConnection, "connected", property(lambda self: False))
    assert ps.portfolio_status() is None


def test_health_answers_when_the_portfolio_read_fails(monkeypatch, clock_at):
    monkeypatch.setattr(IBConnection, "connected", property(lambda self: True))
    monkeypatch.setattr(ib_connection, "get_ib", lambda: SimpleNamespace())  # no positions()
    assert ps.portfolio_status() is None


class LateRowIB(PortfolioIB):
    """A fresh fill: the position is there, its portfolio row arrives after a few reads (12-07 10:49: ~1 s)."""

    def __init__(self, held, shown, row_after):
        super().__init__(held, shown)
        self.reads, self.row_after = 0, row_after

    def portfolio(self):
        self.reads += 1
        if self.reads > self.row_after:
            self.shown = dict(self.held)
        return super().portfolio()


def test_a_fresh_fill_whose_row_is_on_its_way_is_waited_for_not_refused(monkeypatch, clock_at):
    monkeypatch.setattr(ps, "FILL_SETTLE_POLL_S", 0.0)
    ib = _install(
        monkeypatch, LateRowIB({EFA: 19, KO: 1}, {EFA: 19}, row_after=3)
    )  # KO just bought
    r = api_request("GET", "/positions/")
    assert r.status_code == 200 and sorted(p["symbol"] for p in r.json()["data"]) == ["EFA", "KO"]
    assert ib.reads > 3  # it waited for the row
    ib2 = _install(monkeypatch, LateRowIB({KO: 1}, {}, row_after=2))
    assert api_request("GET", "/account/portfolio").status_code == 200 and ib2.reads > 2


def test_an_old_gap_still_refuses_at_once(monkeypatch, clock_at):
    ib = _install(monkeypatch, LateRowIB({EFA: 19}, {}, row_after=10**6))
    ps._missing_since[EFA.conId] = (
        clock_at[0] - ps.FILL_SETTLE_S
    )  # missing for 2 s already (a TWS restart)
    r = api_request("GET", "/positions/")
    assert r.status_code == 503 and "EFA" in r.json()["detail"]
    assert ib.reads == 1  # no waiting


def test_a_fresh_gap_that_never_heals_refuses_after_the_wait(monkeypatch, clock_at):
    monkeypatch.setattr(ps, "FILL_SETTLE_POLL_S", 0.0)
    ib = _install(monkeypatch, LateRowIB({EFA: 19}, {}, row_after=10**6))
    assert api_request("GET", "/positions/").status_code == 503
    assert ib.reads == ps.FILL_SETTLE_POLLS + 1  # the polls, then the final read
