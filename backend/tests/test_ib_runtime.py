"""/health ib_runtime: ib_async's own counts on the current IB session
(``IB.runtimeState()``). Driven through a real IB; only the socket is stubbed."""

import asyncio
import time

import pytest
from ib_async import IB, Stock

from app.core.ib_connection import ib_connection
from app.services import data_feed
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
