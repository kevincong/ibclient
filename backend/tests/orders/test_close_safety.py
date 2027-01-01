"""Closes and quick orders decide on TWS's open-order list as of now, and never sell into a
stop or combo still working (code review 2026-12-12, items 9 and the lower-impact list):

- a close (stock or option) or the open-orders list refuses when TWS's list can't be read,
  instead of deciding on ib_async's cache, which misses other clients' recent orders; flatten-all
  then closes only the positions the cache shows no other client's order on;
- a quick order that exits or reverses a position cancels its resting exits first, as a
  close does, and sizes from the position as it stands after the cancels;
- an option leg close refuses while a working combo order includes the leg;
- an order lookup by id prefers our own order when another client's carries the same id.
"""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from ib_async import ComboLeg, Contract, Option, Stock

from app.core.errors import (
    BadRequestError,
    NotConnectedError,
    UpstreamTimeoutError,
)
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection
from app.core.market_calendar import NY
from app.core.orders import routing
from app.services.market.market_service import market_service
from app.services.market.option_service import option_service
from app.services.orders import order_service as order_mod
from app.services.orders import position_service as position_mod
from app.services.orders.order_service import order_service
from app.services.orders.position_service import position_service
from tests.orders.test_services import FakeIB, FakeTrade, _pos

AAPL = Stock("AAPL", "", "USD", conId=1)


def _order(order_id, client_id, action="SELL"):
    return SimpleNamespace(
        orderId=order_id, clientId=client_id, permId=0, action=action, account=""
    )


@pytest.fixture
def broker(monkeypatch):
    """A FakeIB that knows its own client id (1) and whose open-order list is every resting
    order, any client's, as TWS's is; RTH, routing pinned, AAPL's contract and quote stubbed."""

    def install(positions, shortable=True):
        ib = FakeIB(positions)
        ib.client = SimpleNamespace(clientId=1)
        ib.fills = lambda: []
        ib.trades = lambda: list(ib.resting)

        async def all_open():
            return list(ib.resting)

        ib.reqAllOpenOrdersAsync = all_open
        monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
        monkeypatch.setattr(position_mod, "_current_session", lambda: "RTH")
        monkeypatch.setattr(order_mod, "_current_session", lambda: "RTH")
        monkeypatch.setattr(
            routing,
            "now_ny",
            lambda: datetime.fromisoformat("2026-12-03 11:00").replace(tzinfo=NY),
        )
        monkeypatch.setattr(routing, "PINNED_VENUE", None)

        async def stock(symbol, exchange="SMART"):
            return Stock(symbol, exchange, "USD", conId=AAPL.conId if symbol == "AAPL" else 9)

        async def price(contract):
            return 100.0

        async def is_shortable(contract):
            return shortable

        monkeypatch.setattr(contracts, "stock", stock)
        monkeypatch.setattr(market_service, "get_contract_price", price)
        monkeypatch.setattr(market_service, "is_shortable", is_shortable)
        monkeypatch.setattr(order_mod, "get_quick_order_amount", lambda: 500)  # 5 shares
        return ib

    return install


def _unreadable(ib):
    async def fails():
        raise ConnectionError("socket closed")

    ib.reqAllOpenOrdersAsync = fails


# --- closes and the open-orders list: TWS's list as of now, or an error ---


def test_a_close_is_refused_when_tws_open_order_list_cant_be_read(broker):
    """A failed read fell back to ib_async's cache, which misses another client's stop placed
    since the last read: the close went out and that stop then worked against the flat
    position. Now nothing is cancelled or sent, and the caller is told to try again."""
    ib = broker([_pos(AAPL, 10)])
    ib.resting = [FakeTrade(AAPL, _order(5, 1))]  # our stop, in the cache
    _unreadable(ib)

    with pytest.raises(NotConnectedError, match="nothing was cancelled or sent"):
        asyncio.run(position_service.close_position("AAPL"))
    assert ib.placed == [] and ib.cancelled == []


def test_flatten_all_closes_what_is_safe_when_the_list_cant_be_read(broker):
    """The kill switch may be needed exactly while TWS is slow (review on #479). On a failed
    read it closes each position whose cached list shows no other client's order (our own are
    complete in the cache), marked with a warning, and refuses the rest, sending nothing."""
    msft = Stock("MSFT", "", "USD", conId=9)
    ib = broker([_pos(AAPL, 10), _pos(msft, 5)])
    ib.resting = [FakeTrade(AAPL, _order(5, 1)), FakeTrade(msft, _order(7, 0))]  # ours; TWS's
    _unreadable(ib)

    rows = {r["symbol"]: r for r in asyncio.run(position_service.close_all_positions())}

    assert "warning" in rows["AAPL"] and rows["AAPL"]["cancelledOrders"] == [5]
    assert rows["MSFT"]["status"] == "Refused" and "[7]" in rows["MSFT"]["error"]
    assert ib.cancelled == [5]
    assert [(c.conId, o.action, o.totalQuantity) for c, o in ib.placed] == [(1, "SELL", 10)]


def test_a_close_still_goes_out_when_the_list_is_read(broker):
    ib = broker([_pos(AAPL, 10)])
    ib.resting = [FakeTrade(AAPL, _order(5, 1))]

    result = asyncio.run(position_service.close_position("AAPL"))

    assert ib.cancelled == [5] and result["cancelledOrders"] == [5]
    assert ib.placed[0][1].action == "SELL" and ib.placed[0][1].totalQuantity == 10


def test_the_open_orders_list_is_an_error_not_the_cache(broker, monkeypatch):
    """An algo's restart reconcile read a cached list as "no stop working" and placed a second
    stop. The list is TWS's as of now, else the error; a timeout stays a 504."""
    ib = broker([_pos(AAPL, 10)])
    ib.resting = [FakeTrade(AAPL, _order(5, 1))]
    _unreadable(ib)
    with pytest.raises(NotConnectedError):
        asyncio.run(order_service.get_open_orders())

    async def silent():
        await asyncio.sleep(1)

    ib.reqAllOpenOrdersAsync = silent
    monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 0.05)
    with pytest.raises(UpstreamTimeoutError, match="nothing was cancelled or sent"):
        asyncio.run(order_service.get_open_orders())


def test_an_order_lookup_prefers_our_own_order_when_ids_collide(broker):
    """Ids are per client: an MCP server's order 42 must not answer for ours."""
    ib = broker([])
    theirs, ours = FakeTrade(AAPL, _order(42, 101, "BUY")), FakeTrade(AAPL, _order(42, 1))
    ib.resting = [theirs, ours]
    assert order_service._find_trade(ib, 42) is ours

    ib.resting = [theirs]  # only theirs carries the id: still found
    assert order_service._find_trade(ib, 42) is theirs
    assert order_service._find_trade(ib, 7) is None


# --- quick orders against a position ---


@pytest.mark.parametrize("shortable, qty, kind", [(False, 10, "exit_only"), (True, 15, "reverse")])
def test_a_quick_order_out_of_a_long_cancels_its_stop_first(broker, shortable, qty, kind):
    """A quick SELL out of a long left the long's SELL stop working; when it triggered later it
    sold again, into a short nobody asked for. The stop is cancelled (and confirmed) first."""
    ib = broker([_pos(AAPL, 10)], shortable=shortable)
    stop = FakeTrade(AAPL, _order(5, 1))
    ib.resting = [stop]

    result = asyncio.run(order_service.place_quick_order("AAPL", "SELL"))

    assert ib.cancelled == [5] and stop.orderStatus.status == "Cancelled"
    assert result["cancelledOrders"] == [5] and result["orders"][0]["type"] == kind
    _, order = ib.placed[0]
    assert order.action == "SELL" and order.totalQuantity == qty


def test_a_quick_cover_of_a_short_cancels_its_buy_stop_first(broker):
    ib = broker([_pos(AAPL, -4)], shortable=False)
    ib.resting = [FakeTrade(AAPL, _order(6, 1, "BUY"))]

    result = asyncio.run(order_service.place_quick_order("AAPL", "BUY"))

    assert ib.cancelled == [6] and result["orders"][0]["type"] == "exit_only"
    assert ib.placed[0][1].action == "BUY" and ib.placed[0][1].totalQuantity == 4


def test_a_quick_exit_is_refused_while_another_clients_stop_works(broker):
    """Our cancel can't remove a TWS stop: exiting anyway would leave it to open a short."""
    ib = broker([_pos(AAPL, 10)])
    ib.resting = [FakeTrade(AAPL, _order(9, 0))]

    with pytest.raises(BadRequestError, match=r"AAPL: not closed.*TWS"):
        asyncio.run(order_service.place_quick_order("AAPL", "SELL"))
    assert ib.placed == [] and ib.cancelled == []


def test_a_quick_exit_is_refused_when_the_open_order_list_cant_be_read(broker):
    ib = broker([_pos(AAPL, 10)])
    ib.resting = [FakeTrade(AAPL, _order(5, 1))]
    _unreadable(ib)

    with pytest.raises(NotConnectedError):
        asyncio.run(order_service.place_quick_order("AAPL", "SELL"))
    assert ib.placed == [] and ib.cancelled == []


def test_a_quick_exit_sends_nothing_when_the_stop_filled_first(broker):
    """The stop filled before its cancel landed: the long is gone, so an exit-only quick SELL
    (not shortable) has nothing left to sell and sends nothing."""
    ib = broker([_pos(AAPL, 10)], shortable=False)
    ib.resting = [FakeTrade(AAPL, _order(5, 1))]
    ib.on_cancel = lambda trade: setattr(ib, "_positions", [])

    result = asyncio.run(order_service.place_quick_order("AAPL", "SELL"))

    assert result["status"] == "AlreadyFlat" and result["orders"] == []
    assert ib.placed == []


def test_a_quick_order_that_opens_a_position_leaves_other_orders_alone(broker):
    """No position to exit: nothing is cancelled, and no open-orders read is needed."""
    msft = Stock("MSFT", "", "USD", conId=9)
    ib = broker([_pos(msft, 10)])
    ib.resting = [FakeTrade(msft, _order(5, 1))]
    _unreadable(ib)

    result = asyncio.run(order_service.place_quick_order("AAPL", "BUY"))

    assert ib.cancelled == [] and result["cancelledOrders"] == []
    assert ib.placed[0][1].action == "BUY" and ib.placed[0][1].totalQuantity == 5


# --- option leg closes and working combos ---


def test_an_option_leg_close_is_refused_while_a_working_combo_includes_it(broker, monkeypatch):
    """The close cancels exit-side orders on the leg's own conId only, so a working combo
    (BAG) order holding the leg was left alone: the combo and the leg close could both fill
    and over-close the leg. The close is refused, naming the combo, until it is gone."""
    call = Option("XYZ", "20991218", 100.0, "C", "SMART", conId=555)
    call.localSymbol = "XYZ 991218C100"
    ib = broker([_pos(call, 2)])

    async def options(symbol, specs, trading_class="", multiplier="100"):
        return [call]

    monkeypatch.setattr(contracts, "options", options)
    monkeypatch.setattr(contracts, "option_market_rule", lambda c: None)
    bag = Contract(
        secType="BAG",
        symbol="XYZ",
        comboLegs=[
            ComboLeg(conId=call.conId, ratio=1, action="SELL"),
            ComboLeg(conId=556, ratio=1, action="BUY"),
        ],
    )
    combo = FakeTrade(bag, _order(7, 1, "BUY"))
    ib.resting = [combo]

    with pytest.raises(BadRequestError, match=r"combo order\(s\) 7 include this leg"):
        asyncio.run(option_service.close_position(call.conId, limit_price=1.5))
    assert ib.placed == [] and ib.cancelled == []

    combo.orderStatus.status = "Cancelled"
    result = asyncio.run(option_service.close_position(call.conId, limit_price=1.5))
    assert (result["action"], result["quantity"]) == ("SELL", 2)
    assert ib.placed[0][0].conId == call.conId


# --- flatten-all: TWS's list read again per position; positions re-read after each pass ---


def test_flatten_all_reads_tws_list_again_before_each_close(broker):
    """One read for the whole list aged by every close before it (each waits for its cancels)
    while the algos keep trading (review 12-18): a TWS stop placed on MSFT after the first read
    reached ib_async's cache only through a later read, so MSFT was sold with that stop still
    working against it. Each close now reads the list again, and MSFT is refused."""
    msft = Stock("MSFT", "", "USD", conId=9)
    ib = broker([_pos(AAPL, 10), _pos(msft, 5)])
    tws_stop = FakeTrade(msft, _order(7, 0))
    reads = []

    async def all_open():
        reads.append(1)
        if len(reads) == 2:  # placed in TWS while AAPL was being closed
            ib.resting.append(tws_stop)
        return list(ib.resting)

    ib.reqAllOpenOrdersAsync = all_open

    rows = {r["symbol"]: r for r in asyncio.run(position_service.close_all_positions())}

    assert len(reads) == 2
    assert rows["AAPL"]["status"] == "Submitted"
    assert rows["MSFT"]["status"] == "Error" and "cancel it" in rows["MSFT"]["error"]
    assert [c.conId for c, _ in ib.placed] == [1]


def test_flatten_all_closes_a_position_opened_while_it_ran(broker):
    """The positions were read once: one an algo opened during the closes was never looked
    at. Each pass now re-reads them; what a pass handled isn't closed again (its close may
    still be filling: here the fake account keeps showing AAPL), and what keeps appearing
    after the last pass is reported, not left silently open."""
    nvda = Stock("NVDA", "", "USD", conId=9)
    positions = [_pos(AAPL, 10)]
    ib = broker(positions)
    amd, tsla = Stock("AMD", "", "USD", conId=11), Stock("TSLA", "", "USD", conId=12)
    opened = iter([_pos(nvda, 4), _pos(amd, 3), _pos(tsla, 2)])

    def place(contract, order):  # an algo enters again after every close
        order.orderId = len(ib.placed) + 1
        ib.placed.append((contract, order))
        positions.append(next(opened))
        return FakeTrade(contract, order)

    ib.placeOrder = place

    rows = asyncio.run(position_service.close_all_positions())

    statuses = [(r["symbol"], r["status"]) for r in rows]
    assert statuses[:3] == [("AAPL", "Submitted"), ("NVDA", "Submitted"), ("AMD", "Submitted")]
    assert statuses[3:] == [("TSLA", "Residual")]  # opened after the third pass
    assert [c.conId for c, _ in ib.placed] == [1, 9, 11]
