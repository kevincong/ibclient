"""Overlapping "all open orders" requests, against ib_async's real wrapper: it
keeps one slot for the answer, so two at once lose an order."""

import asyncio

import pytest
from ib_async import IB, Order, OrderState, Stock

from app.core.errors import UpstreamTimeoutError
from app.core.ib_connection import ib_connection
from app.services import order_service as order_mod
from app.services.order_service import OrderService


class SplitAnswerIB(IB):
    """TWS answering each request with orders 60 and 61, in two packets."""

    def __init__(self, silent: bool = False):
        super().__init__()
        self.wrapper.clientId = 1
        self.client.updateReqId = lambda order_id: None
        self.client.reqAllOpenOrders = self._answer
        self.silent, self.asked = silent, 0

    def _answer(self):
        self.asked += 1
        if not self.silent:
            loop = asyncio.get_running_loop()
            base = 0.02
            loop.call_later(base, self._feed, 60)
            loop.call_later(base + 0.02, self._feed, 61)
            loop.call_later(base + 0.02, self.wrapper.openOrderEnd)

    def _feed(self, order_id):
        order = Order(orderId=order_id, clientId=1, permId=order_id * 10, orderType="MKT")
        self.wrapper.openOrder(order_id, Stock("AAA"), order, OrderState(status="PreSubmitted"))


def ids(trades):
    return sorted(t.order.orderId for t in trades)


def install(monkeypatch, ib):
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    return OrderService()


def test_overlapping_requests_lose_an_order_without_the_lock():
    async def run():
        ib = SplitAnswerIB()
        first = ib.reqAllOpenOrdersAsync()
        await asyncio.sleep(0.03)  # 60 has arrived, 61 hasn't
        second = await ib.reqAllOpenOrdersAsync()
        return first.done(), ids(second)

    answered, second = asyncio.run(run())
    assert not answered and second == [61]  # why requests must take turns


def test_overlapping_requests_each_get_the_whole_list(monkeypatch):
    async def run():
        service = install(monkeypatch, SplitAnswerIB())
        first = asyncio.create_task(service.all_open_orders())
        await asyncio.sleep(0.03)
        second = asyncio.create_task(service.all_open_orders())
        return ids(await first), ids(await second)

    assert asyncio.run(run()) == ([60, 61], [60, 61])


def test_a_silent_tws_times_out_everyone_and_frees_the_slot(monkeypatch):
    monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 0.1)

    async def run():
        ib = SplitAnswerIB(silent=True)
        service = install(monkeypatch, ib)
        results = await asyncio.gather(
            *(service.all_open_orders() for _ in range(3)), return_exceptions=True
        )
        assert all(isinstance(r, UpstreamTimeoutError) for r in results)
        ib.silent = False
        return ids(await service.all_open_orders())

    assert asyncio.run(run()) == [60, 61]


def test_refresh_falls_back_to_the_cached_view(monkeypatch):
    monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 0.05)

    async def run():
        ib = SplitAnswerIB(silent=True)
        service = install(monkeypatch, ib)
        assert await service.refresh_open_orders() is ib

    asyncio.run(run())


@pytest.mark.parametrize("n", [2, 5])
def test_every_caller_asks_tws_itself(monkeypatch, n):
    """A caller that has just cancelled needs a list newer than its cancel: an
    answer already on its way for someone else isn't shared."""

    async def run():
        ib = SplitAnswerIB()
        service = install(monkeypatch, ib)
        await asyncio.gather(*(service.all_open_orders() for _ in range(n)))
        return ib.asked

    assert asyncio.run(run()) == n
