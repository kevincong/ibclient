"""A history request IB doesn't answer in time is an error (504), not an empty list.

ib_async's own timeout returned [] and the backend answered success with no bars:
indistinguishable from "no bars" (IB's error 162), so `backtest fetch` stepped a week back
over it and left a hole (12-02 evening: SOXL / SPY / T timed out for minutes). Driven
through ib_async's real reqHistoricalDataAsync; only the socket is stubbed."""

import asyncio

import pytest
from ib_async import IB, Stock

from app.core.errors import UpstreamTimeoutError
from app.core.ib.ib_connection import ib_connection
from app.services.market import market_service as ms
from app.services.market.market_service import market_service

SPY = Stock("SPY", "SMART", "USD", conId=756733)


@pytest.fixture
def silent_ib(monkeypatch):
    """TWS that takes history requests and never answers them."""
    ib = IB()
    ib.wrapper.clientId = 1
    ib.sent = []
    ids = iter(range(700, 9_000))
    ib.client.getReqId = lambda: next(ids)
    ib.client.reqHistoricalData = lambda reqId, *a, **k: ib.sent.append(("req", reqId))
    ib.client.cancelHistoricalData = lambda reqId: ib.sent.append(("cancel", reqId))
    ib.isConnected = ib.client.isConnected = lambda: True
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    monkeypatch.setattr(ms, "HISTORY_TIMEOUT", 0.05)
    return ib


def test_a_history_timeout_is_an_error_and_cancels_the_request(silent_ib):
    with pytest.raises(UpstreamTimeoutError, match="historical data for SPY"):
        asyncio.run(market_service.get_contract_history(SPY, "1 min", "1 D", use_rth=False))
    req = silent_ib.sent[0][1]
    assert silent_ib.sent == [("req", req), ("cancel", req)]  # IB is told to stop


def test_a_relative_volume_timeout_is_an_error(silent_ib, monkeypatch):
    async def stock(symbol):
        return SPY

    monkeypatch.setattr(ms.contracts, "stock", stock)
    market_service._rvol_cache.clear()
    with pytest.raises(UpstreamTimeoutError, match="relative volume"):
        asyncio.run(market_service.get_relative_volume("SPY"))


def test_the_quotes_bar_close_fallback_survives_a_timeout(silent_ib):
    """A quote without bid / ask falls back to the last bar close, then to IB's close
    tick: a history timeout there must not fail the quote."""
    market_service._last_close.clear()
    assert asyncio.run(market_service._last_bar_close(SPY)) is None


def test_history_fails_fast_while_tws_has_lost_ibs_servers(silent_ib, monkeypatch):
    """12-10 night: with TWS cut off from IB's servers the data feed probe's SPY history (every
    5 min) and any other bar / tick request still went to IB, waited out the 30 s timeout and its
    cancel drew error 366. Now refused at once with a 503 (not [], which reads as "no bars"),
    nothing sent; the same requests go out again once the link is back."""
    from app.core.errors import NotConnectedError

    async def stock(symbol):
        return SPY

    monkeypatch.setattr(ms.contracts, "stock", stock)
    market_service._rvol_cache.clear()
    market_service._flow_cache.clear()
    monkeypatch.setattr(ib_connection, "server_connected", False)
    for call in (
        market_service.get_contract_history(SPY, "1 min", "1 D", use_rth=False),
        market_service.get_history("SPY", "1 min", "1800 S", False),
        market_service.get_relative_volume("SPY"),
        market_service.get_order_flow("SPY"),
    ):
        with pytest.raises(NotConnectedError, match="IBKR's servers"):
            asyncio.run(call)
    assert silent_ib.sent == []  # nothing asked of IB
    monkeypatch.setattr(ib_connection, "server_connected", True)
    with pytest.raises(UpstreamTimeoutError):
        asyncio.run(market_service.get_contract_history(SPY, "1 min", "1 D", use_rth=False))
    assert silent_ib.sent[0][0] == "req"
