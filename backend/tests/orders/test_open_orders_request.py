"""Overlapping "all open orders" requests, against ib_async's real wrapper.

ib_async 2 kept one slot for the answer, so two at once lost an order; ib_async 3 joins an
overlapping request to the one in flight. Either way each caller must get a list asked for
after its own call (a caller that has just cancelled needs a list newer than the cancel), so
the service sends one request at a time."""

import asyncio

import pytest
from ib_async import IB, Order, OrderState, Stock

from app.core.errors import UpstreamTimeoutError
from app.core.ib.ib_connection import ib_connection
from app.services.orders import order_service as order_mod
from app.services.orders.order_service import OrderService


class SplitAnswerIB(IB):
    """TWS answering each request with orders 60 and 61, in two packets. While ``silent`` it
    answers nothing; once it speaks again it answers the requests it held, in order, as a
    TWS that hung and recovered does."""

    def __init__(self, silent: bool = False):
        super().__init__()
        self.wrapper.clientId = 1
        self.client.updateReqId = lambda order_id: None
        self.client.reqAllOpenOrders = self._answer
        self.silent, self.asked, self.held = silent, 0, 0

    def _answer(self):
        self.asked += 1
        self.held += 1
        if not self.silent:
            loop = asyncio.get_running_loop()
            for i in range(self.held):
                base = 0.02 + 0.05 * i
                loop.call_later(base, self._feed, 60)
                loop.call_later(base + 0.02, self._feed, 61)
                loop.call_later(base + 0.02, self.wrapper.openOrderEnd)
            self.held = 0

    def _feed(self, order_id):
        order = Order(orderId=order_id, clientId=1, permId=order_id * 10, orderType="MKT")
        self.wrapper.openOrder(order_id, Stock("AAA"), order, OrderState(status="PreSubmitted"))


def ids(trades):
    return sorted(t.order.orderId for t in trades)


def install(monkeypatch, ib):
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    return OrderService()


def test_without_the_lock_an_overlapping_request_gets_an_older_answer():
    async def run():
        ib = SplitAnswerIB()
        first = ib.reqAllOpenOrdersAsync()
        await asyncio.sleep(0.03)  # 60 has arrived, 61 hasn't
        second = await ib.reqAllOpenOrdersAsync()
        return ids(await first), ids(second), ib.asked

    first, second, asked = asyncio.run(run())
    # ib_async 3 joins the second call to the first: one request, sent before the second call
    assert first == second == [60, 61] and asked == 1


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

        async def caller(delay):
            await asyncio.sleep(delay)
            return await service.all_open_orders()

        # Started 10 ms apart, each caller's deadline comes after the previous one's, so
        # each gets the freed lock and sends a request TWS holds (the worst case; on a slow
        # runner callers started together spread out the same way).
        results = await asyncio.gather(
            *(caller(0.01 * i) for i in range(3)), return_exceptions=True
        )
        assert all(isinstance(r, UpstreamTimeoutError) for r in results)
        assert ib.asked == 3
        ib.silent = False
        # The recovered TWS answers the 3 held requests first, ~0.05 s apart: the next
        # caller's own answer comes 4th, so it needs more than the 0.1 s used above.
        monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 1.0)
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


def test_an_unanswered_list_is_reported_until_tws_answers(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(order_mod.clock, "monotonic", lambda: now[0])
    monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 0.05)
    ib = SplitAnswerIB(silent=True)
    service = install(monkeypatch, ib)

    async def ask():
        with pytest.raises(UpstreamTimeoutError):
            await service.all_open_orders()

    async def run():
        seen = [service.open_orders_status()]
        await ask()
        now[0] += 200
        await ask()
        seen.append(service.open_orders_status())  # counted from the first one unanswered
        now[0] += order_mod.OPEN_ORDERS_SILENT_STALE_S + 1
        seen.append(service.open_orders_status())  # nobody asked since: not known any more
        await ask()  # hours later: a new count, not one reaching back to the earlier misses
        seen.append(service.open_orders_status())
        ib.silent = False
        # it answers the three requests it held first
        monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 1.0)
        await service.all_open_orders()
        seen.append(service.open_orders_status())
        return seen

    assert [s["unanswered_s"] for s in asyncio.run(run())] == [None, 200, None, 0, None]
    assert service._silent_since is None


def test_health_reports_the_unanswered_list(monkeypatch):
    from app.api import health as health_api

    monkeypatch.setattr(health_api.order_service, "open_orders_status", lambda: {"unanswered_s": 7})
    assert asyncio.run(health_api.health())["open_orders"] == {"unanswered_s": 7}
