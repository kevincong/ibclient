"""2026-12-31: TWS lost one open-order answer as its server link dropped, and every later request timed
out for 7 h, until a restart. The real ib_async registry: it hands the next answer to the request still
expecting the lost one, so while we keep asking nobody ever gets one."""

import asyncio

from ib_async import IB

from app.core import clock
from app.core.errors import UpstreamTimeoutError
from app.core.ib.ib_connection import ib_connection
from app.services.orders import order_service


def lossy_tws(monkeypatch) -> IB:
    """An IB whose TWS answers every open-order request except the first."""
    ib, asked = IB(), []

    def ask():
        asked.append(1)
        if len(asked) > 1:
            asyncio.get_running_loop().call_soon(ib.wrapper.openOrderEnd)

    monkeypatch.setattr(ib.client, "reqAllOpenOrders", ask)
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    monkeypatch.setattr(ib_connection, "unresponsive_since", None)
    monkeypatch.setattr(order_service, "OPEN_ORDERS_TIMEOUT", 0.01)
    return ib


def ask_every(monkeypatch, seconds: float, times: int) -> list[bool]:
    """Whether each of ``times`` requests, ``seconds`` apart on the app's clock, was answered."""
    now = [1000.0]
    monkeypatch.setattr(clock, "monotonic", lambda: now[0])

    async def go():
        service, out = order_service.OrderService(), []
        for _ in range(times):
            try:
                await service.all_open_orders()
                out.append(True)
            except UpstreamTimeoutError:
                out.append(False)
            now[0] += seconds
        return out

    return asyncio.run(go())


def test_a_lost_answer_is_given_up_after_30_s_of_silence(monkeypatch):
    lossy_tws(monkeypatch)
    answered = ask_every(monkeypatch, 10, 6)
    assert answered == [False, False, False, False, True, True]


def test_a_hung_tws_keeps_its_answers_owed(monkeypatch):
    lossy_tws(monkeypatch)
    monkeypatch.setattr(ib_connection, "unresponsive_since", 1.0)  # not even its clock
    assert not any(ask_every(monkeypatch, 10, 6))
