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
    monkeypatch.setattr(order_mod, "OPEN_ORDERS_LOST_AFTER", 0.3)

    async def run():
        ib = SplitAnswerIB(silent=True)
        service = install(monkeypatch, ib)
        results = await asyncio.gather(
            *(service.all_open_orders() for _ in range(3)), return_exceptions=True
        )
        assert all(isinstance(r, UpstreamTimeoutError) for r in results)
        assert ib.asked == 1
        ib.silent = False
        await asyncio.sleep(0.3)  # the unanswered request is given up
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


class LateAnswerIB(SplitAnswerIB):
    """The first request is answered only after it timed out, in two packets
    around the start of the next one."""

    def _answer(self):
        self.asked += 1
        loop = asyncio.get_running_loop()
        if self.asked == 1:
            loop.call_later(0.10, self._feed, 60)  # before the next request starts
            loop.call_later(0.16, self._feed, 61)  # after
            loop.call_later(0.16, self.wrapper.openOrderEnd)
        else:
            loop.call_later(0.10, self._feed, 60)
            loop.call_later(0.10, self._feed, 61)
            loop.call_later(0.10, self.wrapper.openOrderEnd)


def test_a_late_answer_never_ends_the_next_request(monkeypatch):
    monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 0.05)

    async def run():
        service = install(monkeypatch, LateAnswerIB())
        with pytest.raises(UpstreamTimeoutError):
            await service.all_open_orders()
        await asyncio.sleep(0.08)  # 60 of the late answer is in, 61 isn't
        monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 1.0)
        return ids(await service.all_open_orders())

    assert asyncio.run(run()) == [60, 61]


def test_an_answer_that_never_comes_is_given_up_after_a_while(monkeypatch):
    monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 0.05)
    monkeypatch.setattr(order_mod, "OPEN_ORDERS_LOST_AFTER", 0.5)

    async def run():
        ib = SplitAnswerIB(silent=True)
        service = install(monkeypatch, ib)
        for _ in range(3):
            with pytest.raises(UpstreamTimeoutError):
                await service.all_open_orders()
        assert ib.asked == 1, "asked again while an answer was still due"
        ib.silent = False
        await asyncio.sleep(0.5)
        monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 1.0)
        assert ids(await service.all_open_orders()) == [60, 61]

    asyncio.run(run())


def test_a_new_session_owes_no_answer(monkeypatch):
    monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 0.05)

    async def run():
        service = install(monkeypatch, SplitAnswerIB(silent=True))
        with pytest.raises(UpstreamTimeoutError):
            await service.all_open_orders()
        monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 1.0)
        fresh = SplitAnswerIB()
        monkeypatch.setattr(ib_connection, "get_ib", lambda: fresh)  # reconnected
        return ids(await service.all_open_orders())

    assert asyncio.run(run()) == [60, 61]
