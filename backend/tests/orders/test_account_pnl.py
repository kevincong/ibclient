"""The day's P&L (GET /account/pnl) from IB's stream. 2026-12-24: a stream open since 23:45 the evening
before showed +63 CAD at 13:10, when the day stood at -610: it had left out every position opened that
day. A new one was right at once. IB may open a stream with 0 / 0 / 0, its figures following up to a second
later. Driven through ib_async's real subscriptions; only the socket is stubbed."""

import asyncio
import logging
from types import SimpleNamespace

import pytest
from ib_async import IB

from app.core.ib.ib_connection import ib_connection
from app.services import account_service as module
from app.services.account_service import AccountService

FIRST, SECOND = (63.0, -608.0, 120.0), (-610.0, -582.0, -580.0)


@pytest.fixture
def ib(monkeypatch):
    """Answers each new stream as IB does, with the next of ``ib.days``."""
    ib, ids = IB(), iter(range(500, 10_000))
    ib.wrapper.clientId, ib.wrapper.accounts = 1, ["DU1"]
    ib.sent, ib.days, ib.now = [], [FIRST, SECOND], 0.0
    ib.client.getReqId = lambda: next(ids)

    def request(req_id, account, model):
        ib.sent.append("reqPnL")
        if day := ib.days.pop(0):
            loop = asyncio.get_running_loop()
            loop.call_soon(ib.wrapper.pnl, req_id, 0.0, 0.0, 0.0)
            loop.call_later(0.25, ib.wrapper.pnl, req_id, *day)

    ib.client.reqPnL = request
    ib.client.cancelPnL = lambda req_id: ib.sent.append("cancelPnL")
    ib.isConnected = lambda: True
    monkeypatch.setattr(ib_connection, "ib", ib)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: ib.now))
    return ib


def figures(rows):
    ((account, *day),) = [tuple(r.values()) for r in rows]
    assert account == "DU1"
    return tuple(day)


def read(service, times=1):
    async def ask():
        return await asyncio.gather(*(service.get_pnl() for _ in range(times)))

    (answer,) = {figures(rows) for rows in asyncio.run(ask())}
    return answer


def test_a_stream_serves_every_read_and_is_replaced_when_old(ib, caplog):
    service = AccountService()
    assert read(service, 3) == FIRST  # never IB's opening zeros
    ib.now = module.PNL_STREAM_SECONDS
    assert read(service) == FIRST and ib.sent == ["reqPnL"]
    ib.now += 1
    assert read(service, 3) == read(service) == SECOND
    assert ib.sent == ["reqPnL", "cancelPnL", "reqPnL"]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_a_new_connection_starts_its_own(ib, caplog):
    """Nothing to cancel there, however old the last connection's stream was."""
    service = AccountService()
    read(service)
    for stream in ib.wrapper.subscriptions.pnl_subs():
        stream.close()
    ib.sent.clear()
    ib.now = module.PNL_STREAM_SECONDS + 1
    assert read(service) == SECOND and ib.sent == ["reqPnL"]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("day", [(0.0, 0.0, 0.0), None], ids=["an account at zero", "no answer"])
def test_only_a_new_stream_is_waited_for(ib, monkeypatch, day):
    monkeypatch.setattr(module, "PNL_FIRST_UPDATE_TIMEOUT", 0.5)
    ib.days, service = [day], AccountService()
    assert read(service) == (day or (None, None, None))
    ib.now = 0.6

    async def later():
        return await asyncio.wait_for(service.get_pnl(), 0.05)

    assert figures(asyncio.run(later())) == (day or (None, None, None))
