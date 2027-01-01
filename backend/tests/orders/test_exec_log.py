"""backend.log keeps live fills and IB's correction warnings, not every execution IB
re-sends to answer reqExecutions. Driven through ib_async's real wrapper."""

import asyncio
import logging

from ib_async import IB, CommissionReport, Execution, LimitOrder, OrderState, Stock

import app.core.ib.ib_connection  # noqa: F401  (installs the filter)

F = Stock("F", "SMART", "USD", conId=9599491)


def execution(exec_id="0001.01", cum=1):
    return Execution(
        execId=exec_id,
        side="BOT",
        shares=1,
        price=12.5,
        orderId=7,
        clientId=1,
        permId=5,
        cumQty=cum,
        acctNumber="DU1",
    )


def test_echoes_are_dropped_live_fills_and_corrections_kept(caplog):
    ib = IB()
    ib.isConnected = ib.client.isConnected = lambda: True
    ib.wrapper.clientId = 1
    ids = iter(range(500, 600))
    ib.client.getReqId = lambda: next(ids)
    sent = []
    ib.client.reqExecutions = lambda req_id, _f: sent.append(req_id)

    # our order, as TWS echoes it: ib_async has its Trade (as for every order we place)
    order = LimitOrder("BUY", 1, 12.5, orderId=7, clientId=1, permId=5)
    ib.wrapper.openOrder(7, F, order, OrderState(status="Submitted"))

    async def run():
        ib.wrapper.execDetails(-1, F, execution())  # a live fill
        ib.wrapper.commissionReport(CommissionReport(execId="0001.01", commissionAndFees=1.0))
        for _ in range(3):  # three GET /orders/executions
            asking = asyncio.ensure_future(ib.reqExecutionsAsync())
            await asyncio.sleep(0)
            ib.wrapper.execDetails(sent[-1], F, execution())
            ib.wrapper.execDetailsEnd(sent[-1])
            await asking
        ib.wrapper.execDetails(-1, F, execution("0001.02"))  # IB's correction of it

    with caplog.at_level(logging.INFO, logger="ib_async"):
        asyncio.run(run())
    messages = [r.getMessage() for r in caplog.records if r.name == "ib_async.wrapper"]
    assert not [m for m in messages if m.startswith("execDetails Execution(")], "echoes logged"
    assert len([m for m in messages if m.startswith("execDetails: ")]) == 2  # both live
    assert any("looks like a correction" in m for m in messages)
