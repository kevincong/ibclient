"""A close IB refuses after it was sent: the answer is an error, not "sent". The stops were cancelled
for it, and an algo told "sent" books the exit and forgets a position IB still holds. No IBKR."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from ib_async import Option, Stock

from app.core.errors import BadRequestError
from app.core.ib.contracts import contracts
from app.services.market.option_service import option_service
from app.services.orders import order_verdict
from app.services.orders.order_service import order_service
from app.services.orders.position_service import position_service
from conftest import api_request
from tests.orders.test_close_safety import AAPL, _order, broker  # noqa: F401 (fixture)
from tests.orders.test_services import FakeTrade, _pos

MSFT = Stock("MSFT", "", "USD", conId=9)
WHY = "Order rejected - reason: No trading permissions"


@pytest.fixture
def verdicts(broker, monkeypatch):  # noqa: F811
    """``install(positions, {conId: status})``: IB answers each order 30 ms after it was sent, as TWS
    does, with that status (default Filled); ``PartlyFilled`` ends it Cancelled after 4 shares."""
    monkeypatch.setattr(order_verdict, "VERDICT_TIMEOUT", 1.0)

    def install(positions, answers=None):
        ib = broker(positions)
        ib.trades_sent = []

        def place(contract, order):
            order.orderId = 100 + len(ib.placed)
            ib.placed.append((contract, order))
            trade = FakeTrade(contract, order, "PendingSubmit")
            trade.log = []
            ib.trades_sent.append(trade)

            def answer():
                status = (answers or {}).get(contract.conId, "Filled")
                if status == "PartlyFilled":
                    trade.orderStatus.filled, status = 4, "Cancelled"
                elif status in ("Inactive", "Cancelled"):
                    trade.log.append(SimpleNamespace(errorCode=201, message=WHY))
                trade.orderStatus.status = status

            asyncio.get_running_loop().call_later(0.03, answer)
            return trade

        ib.placeOrder = place
        return ib

    return install


@pytest.mark.parametrize("status", ["Inactive", "Cancelled"])
def test_a_rejected_close_is_an_error_naming_the_cancelled_stop(verdicts, status):
    ib = verdicts([_pos(AAPL, 10)], {1: status})
    ib.resting = [FakeTrade(AAPL, _order(5, 1))]
    r = api_request("POST", "/positions/close/AAPL")
    assert r.status_code == 400 and r.json()["success"] is False
    detail = r.json()["detail"]
    assert detail.startswith("AAPL: not closed") and WHY in detail
    assert "[5] were cancelled" in detail and ib.cancelled == [5]


def test_a_filled_close_answers_with_ibs_status(verdicts):
    verdicts([_pos(AAPL, 10)])
    r = api_request("POST", "/positions/close/AAPL")
    assert r.status_code == 200 and r.json()["data"]["status"] == "Filled"


def test_a_close_still_working_is_reported_as_before(verdicts, monkeypatch):
    """Outside RTH a limit can rest: not a refusal, answered once the wait is over."""
    monkeypatch.setattr(order_verdict, "VERDICT_TIMEOUT", 0.1)
    verdicts([_pos(AAPL, 10)], {1: "Submitted"})
    r = api_request("POST", "/positions/close/AAPL")
    assert r.status_code == 200 and r.json()["data"]["status"] == "Submitted"


def test_a_partly_filled_close_is_not_called_refused(verdicts):
    """The caller would put back a stop for every share, more than is left."""
    verdicts([_pos(AAPL, 10)], {1: "PartlyFilled"})
    r = api_request("POST", "/positions/close/AAPL")
    assert r.status_code == 200 and r.json()["data"]["status"] == "Cancelled"


def test_the_algo_client_hears_a_rejected_close_as_failed(verdicts):
    """What top trade rate, ORB and gap decide on: False puts the stop back or retries; True drops
    the position. Their client, over the real route."""
    from main import app
    from utils import BackendClient

    verdicts([_pos(AAPL, 10), _pos(MSFT, 5)], {1: "Inactive"})
    lines = []

    async def run():
        client = BackendClient(lines.append, base_url="http://localhost", ledger=False)
        client.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        )
        async with client.http:
            return await client.close_symbol("AAPL"), await client.close_symbol("MSFT")

    assert asyncio.run(run()) == (False, True)
    assert any(WHY in line for line in lines)


def test_the_kill_switch_names_a_rejected_close(verdicts):
    ib = verdicts([_pos(AAPL, 10), _pos(MSFT, 5)], {1: "Inactive"})
    body = api_request("POST", "/positions/close-all").json()
    assert body["success"] is False and body["detail"] == "Failed to close: AAPL (Error)"
    rows = {r["symbol"]: r for r in body["data"]}
    assert WHY in rows["AAPL"]["error"] and rows["MSFT"]["status"] == "Filled"
    assert len(ib.placed) == 2


def test_the_kill_switch_sends_every_close_before_it_waits(verdicts):
    """One shared wait: a slow verdict on one position must not hold back the next one's close."""
    ib = verdicts([_pos(AAPL, 10), _pos(MSFT, 5)])
    seen = []
    place = ib.placeOrder

    def spy(contract, order):
        seen.append([t.orderStatus.status for t in ib.trades_sent])
        return place(contract, order)

    ib.placeOrder = spy
    asyncio.run(position_service.close_all_positions())
    assert seen == [[], ["PendingSubmit"]]


def test_a_rejected_quick_order_against_a_position_is_an_error(verdicts):
    verdicts([_pos(AAPL, 10)], {1: "Inactive"})
    with pytest.raises(BadRequestError, match="AAPL: not closed"):
        asyncio.run(order_service.place_quick_order("AAPL", "SELL"))


def test_a_rejected_option_close_is_an_error(verdicts, monkeypatch):
    call = Option("XYZ", "20991218", 100.0, "C", "SMART", conId=555)
    call.localSymbol = "XYZ 991218C100"

    async def options(symbol, specs, trading_class="", multiplier="100"):
        return [call]

    monkeypatch.setattr(contracts, "options", options)
    monkeypatch.setattr(contracts, "option_market_rule", lambda c: None)
    verdicts([_pos(call, 2)], {555: "Inactive"})
    with pytest.raises(BadRequestError, match="XYZ 991218C100: not closed"):
        asyncio.run(option_service.close_position(555, limit_price=1.5))


@pytest.mark.parametrize("status, kept", [("Inactive", True), ("Cancelled", False)])
def test_the_reason_that_follows_an_inactive_status_is_kept(status, kept):
    """TWS's order on paper 2026-12-22: the status Inactive, then error 201 with the reason, which
    ib_async drops for an order already ended. IB's note on an ordinary cancel is not a rejection."""
    from ib_async import IB, MarketOrder, OrderStatus, Trade

    from app.core.ib.ib_connection import IBConnection
    from app.services.orders.order_service import trade_info

    conn = IBConnection()
    conn.ib = ib = IB()
    ib.errorEvent += conn._on_error
    ib.wrapper.clientId = 1
    order = MarketOrder("SELL", 10, orderId=7, clientId=1)
    trade = Trade(contract=AAPL, order=order, orderStatus=OrderStatus(orderId=7, status=status))
    ib.wrapper.trades[(1, 7)] = trade

    ib.wrapper.error(7, 201, WHY, "")
    ib.wrapper.error(7, 201, WHY, "")  # said twice, kept once

    assert trade_info(trade)["messages"] == ([f"Error 201, reqId 7: {WHY}"] if kept else [])
    assert (WHY in order_verdict.refusal(trade)) is kept
