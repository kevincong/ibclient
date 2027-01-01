"""/health ib_runtime: ib_async's own counts on the current IB session
(``IB.runtimeState()``). Driven through a real IB; only the socket is stubbed."""

import asyncio
import time

import pytest
from ib_async import IB, Stock

from app.core.ib.ib_connection import ib_connection
from app.services.market import data_feed
from conftest import api_request

SPY = Stock("SPY", "SMART", "USD", conId=756733)


@pytest.fixture
def ib(monkeypatch):
    ib = IB()
    ib.isConnected = ib.client.isConnected = lambda: True
    ib.wrapper.clientId = 1
    ids = iter(range(500, 10_000))
    ib.client.getReqId = lambda: next(ids)
    for name in ("reqMktData", "cancelMktData", "reqMarketRule"):
        setattr(ib.client, name, lambda *a, **k: None)  # TWS answers nothing
    monkeypatch.setattr(ib_connection, "ib", ib)
    monkeypatch.setattr(ib_connection, "connected_at", time.time())
    monkeypatch.setattr(data_feed, "schedule_probe", lambda: None)
    return ib


def test_health_reports_how_requests_ended_streams_and_ib_codes(ib):
    async def session():
        ib.reqMktData(SPY)  # one quote line IB holds for us
        assert await ib.reqMarketRuleAsync(26) is None  # ib_async's 1 s passes
        ib.wrapper.error(-1, 2104, "Market data farm connection is OK", "")
        ib.wrapper.error(999, 200, "No security definition", "")

    asyncio.run(session())
    rt = api_request("GET", "/health").json()["ib_runtime"]
    assert rt["since"]
    assert rt["requests"]["timed_out"] == 1 and rt["requests"]["waiting"] == 0
    assert rt["streams"]["market_data"] == 1
    assert rt["warnings"] == {"2104": 1} and rt["errors"] == {"200": 1}
    assert rt["throttling"] is False


def test_no_session_yet_reports_none(monkeypatch):
    monkeypatch.setattr(ib_connection, "ib", None)
    monkeypatch.setattr(data_feed, "schedule_probe", lambda: None)
    assert api_request("GET", "/health").json()["ib_runtime"] is None


def test_ibs_end_of_scan_162s_are_routine_not_errors(ib, monkeypatch, caplog):
    """IB ends every scanner snapshot with error 162 "API scanner subscription cancelled"
    (~200 an hour on 12-03): kept out of the error counts (162 also means a competing login)
    and out of the log; a real 162 still counts."""
    import logging

    monkeypatch.setattr(ib_connection, "scanner_cancels", 0)
    ib.errorEvent += ib_connection._on_error
    caplog.set_level(logging.INFO, logger="ib_async.wrapper")
    for req in (701, 702, 703):
        ib.wrapper.error(
            req, 162, "Historical Market Data Service error message:API scanner "
            f"subscription cancelled: {req}", "",
        )  # fmt: skip
    ib.wrapper.error(
        704, 162, "Historical Market Data Service error message:HMDS query returned no data", ""
    )
    rt = api_request("GET", "/health").json()["ib_runtime"]
    assert rt["errors"] == {"162": 1}
    assert rt["routine"] == {"162_scanner_cancelled": 3}
    logged = [r.getMessage() for r in caplog.records if r.name == "ib_async.wrapper"]
    assert not [m for m in logged if "scanner subscription cancelled" in m]
    assert [m for m in logged if "HMDS query returned no data" in m]
