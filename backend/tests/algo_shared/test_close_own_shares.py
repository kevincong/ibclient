"""An algo closes its own shares and no more. IB nets an account's shares by symbol: until 2026-12-23
ORB, gap and top trade rate closed the whole position, shares bought by hand included, and order flow
sold shares again that a flatten-all had already sold, which opened a short."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import gap_continuation_algo as gap
import httpx
import opening_range_breakout_algo as orb
import pytest
import top_trade_rate_algo as ttr
import turn_day_algo as ofi
from ib_async import Option, Stock

import utils
import utils.client as client
from app.core import clock
from app.core.errors import NotFoundError
from app.core.orders.order_tags import ORDER_REF
from app.services.orders import position_service as position_mod
from app.services.orders.position_service import position_service
from tests.orders.test_close_safety import broker as ib_broker  # noqa: F401
from tests.orders.test_services import FakeTrade, _pos
from utils.market_hours import NY

NOW = datetime(2026, 7, 8, 13, 0, tzinfo=NY)
SYM = "SPY"
STOP_ID = 77
AAPL = Stock("AAPL", "", "USD", conId=1)


# --- the backend ---


def _exit(order_id, ref, action="SELL"):
    return FakeTrade(
        AAPL,
        SimpleNamespace(
            orderId=order_id, clientId=1, permId=0, action=action, account="", orderRef=ref
        ),
    )


def _close(shares, ref="algo:orb"):
    token = ORDER_REF.set(ref)
    try:
        return asyncio.run(position_service.close_position("AAPL", shares))
    finally:
        ORDER_REF.reset(token)


@pytest.mark.parametrize("side, action", [(1, "SELL"), (-1, "BUY")])
def test_a_part_leaves_the_other_shares_and_their_stop(ib_broker, side, action):  # noqa: F811
    ib = ib_broker([_pos(AAPL, side * 15)])
    ib.resting = [_exit(5, "algo:orb", action), _exit(6, "manual:dashboard", action)]
    _close(side * 10)
    assert ib.cancelled == [5]
    assert [(o.action, o.totalQuantity) for _, o in ib.placed] == [(action, 10)]


def test_shares_its_stop_sold_during_the_cancel_arent_sold_again(ib_broker):  # noqa: F811
    ib = ib_broker([_pos(AAPL, 15)])
    ib.resting = [_exit(5, "algo:orb")]

    def fills(trade):
        trade.orderStatus.filled = 4
        ib._positions = [_pos(AAPL, 11)]

    ib.on_cancel = fills
    _close(10)
    assert ib.placed[0][1].totalQuantity == 6


def test_all_of_the_position_is_closed_as_before(ib_broker):  # noqa: F811
    ib = ib_broker([_pos(AAPL, 10)])
    ib.resting = [_exit(5, "algo:orb"), _exit(6, "manual:dashboard")]
    _close(12)  # the caller's count is behind: never more than is held
    assert ib.cancelled == [5, 6] and ib.placed[0][1].totalQuantity == 10


@pytest.fixture
def lagging(ib_broker, monkeypatch):  # noqa: F811
    """TWS's position list goes from ``shown`` to ``held`` a moment after a fill ``ago`` seconds back. On paper,
    2026-12-24: 2 shares bought by hand, then 3 by the algo, and the list said 3 for 1.7 s."""

    def install(shown, held, ago):
        monkeypatch.setattr(position_mod, "POSITIONS_LAG_S", 0.1)
        ib, filled = ib_broker(shown), clock.now(UTC) - timedelta(seconds=ago)
        option = Option("AAPL", "20261218", 200, "C", "SMART", conId=999)
        fills = [(AAPL, filled), (AAPL, filled - timedelta(hours=1)), (option, clock.now(UTC))]
        ib.fills = lambda: [SimpleNamespace(contract=c, time=t) for c, t in fills]
        late = filled + timedelta(seconds=0.1)
        ib.positions = lambda: held if clock.now(UTC) >= late else shown
        return ib

    return install


def test_a_close_right_after_a_fill_leaves_the_others_stop(lagging):
    ib = lagging([_pos(AAPL, 3)], [_pos(AAPL, 5)], ago=0.02)
    ib.resting = [_exit(5, "algo:orb"), _exit(6, "manual:dashboard")]
    _close(3)
    assert ib.cancelled == [5] and ib.placed[0][1].totalQuantity == 3


def test_a_position_opened_a_moment_ago_is_found(lagging):
    lagging([], [_pos(AAPL, 3)], ago=0.02)
    assert _close(None)["quantity"] == 3


def test_the_kill_switch_closes_a_position_opened_a_moment_ago(lagging):
    ib = lagging([], [_pos(AAPL, 3)], ago=0.02)
    rows = asyncio.run(position_service.close_all_positions())
    assert [(r["symbol"], r["quantity"]) for r in rows] == [("AAPL", 3)] and len(ib.placed) == 1


@pytest.mark.parametrize("ago, waits", [(3600, 0), (0.11, 0), (0.05, 0.05), (-30, 0.1)])
def test_a_close_waits_only_after_a_fresh_fill(lagging, monkeypatch, ago, waits):
    lagging([_pos(AAPL, 5)], [_pos(AAPL, 5)], ago)
    slept, sleep = [], asyncio.sleep

    async def counted(seconds):
        slept.append(seconds)
        await sleep(0)

    monkeypatch.setattr(position_mod.asyncio, "sleep", counted)
    asyncio.run(position_mod._position_list_settled("AAPL"))
    assert sum(slept) == pytest.approx(waits, abs=0.02) and len(slept) == bool(waits)
    asyncio.run(position_mod._position_list_settled("MSFT"))  # another stock's fill
    assert len(slept) == bool(waits)
    asyncio.run(position_mod._position_list_settled())  # any stock's
    assert len(slept) == 2 * bool(waits)


def test_a_position_on_the_other_side_isnt_the_callers(ib_broker):  # noqa: F811
    ib = ib_broker([_pos(AAPL, -5)])
    with pytest.raises(NotFoundError, match="No long"):
        _close(10)
    assert ib.placed == [] and ib.cancelled == []


# --- the algos ---


def hold(broker, algo, mine, account):
    broker.positions[SYM] = {
        "symbol": SYM, "position": account, "avgCost": 100.0, "marketPrice": 100.0,
    }  # fmt: skip
    broker.quotes[SYM] = {
        "symbol": SYM, "bid": 99.99, "ask": 100.01, "last": 100.0, "spread_pct": 0.0002,
    }  # fmt: skip
    broker.orders.append({"symbol": SYM, "orderId": STOP_ID, "quantity": 10, "_kind": "stop"})
    algo.backend.ledger.add(SYM, mine)


def orb_close(algo):
    pos = orb.ActivePosition(SYM, 10, 100.0, 98.0, NOW - timedelta(minutes=5), hard_stop_id=STOP_ID)
    algo.active[SYM] = pos
    return algo.active, lambda: algo._flatten_all()


def gap_close(algo):
    pos = gap.ActivePosition(SYM, 1, 10, 100.0, 98.0, NOW - timedelta(minutes=5), stop_id=STOP_ID)
    algo.active[SYM] = pos
    return algo.active, lambda: algo._flatten_all()


def ttr_close(algo):
    pos = ttr.ActivePosition(SYM, 10, 100.0, NOW - timedelta(minutes=5), hard_stop_id=STOP_ID)
    algo.active_positions[SYM] = pos
    return algo.active_positions, lambda: algo._flatten_all()


def ttr_close_now(algo):
    book, _ = ttr_close(algo)
    return book, lambda: algo._close_now(book[SYM], "time")


CLOSES = [
    (orb, "OpeningRangeBreakoutAlgo", orb_close),
    (gap, "GapContinuationAlgo", gap_close),
    (ttr, "TopTradeRateAlgo", ttr_close),
    (ttr, "TopTradeRateAlgo", ttr_close_now),
]


@pytest.fixture
def make(broker, monkeypatch):
    def install(module, cls):
        monkeypatch.setattr(module, "now_ny", lambda: NOW)
        algo = getattr(module, cls)()
        algo.backend.http = broker.client()
        return algo

    return install


@pytest.mark.parametrize("module, cls, setup", CLOSES, ids=["orb", "gap", "ttr", "ttr-now"])
def test_a_close_leaves_shares_bought_by_hand(broker, make, module, cls, setup):
    algo = make(module, cls)
    hold(broker, algo, mine=10, account=15)
    book, close = setup(algo)
    asyncio.run(close())
    assert broker.closes == [(SYM, 10)] and broker.positions[SYM]["position"] == 5
    assert not book


@pytest.mark.parametrize("module, cls, setup", CLOSES, ids=["orb", "gap", "ttr", "ttr-now"])
def test_nothing_is_closed_once_its_stop_sold_everything(broker, make, module, cls, setup):
    """5 shares bought by hand stay: the account isn't flat, but the algo is."""
    algo = make(module, cls)
    hold(broker, algo, mine=10, account=5)
    broker.orders[0]["_filled"] = 10
    broker.status[STOP_ID] = "Filled"
    book, close = setup(algo)
    asyncio.run(close())
    assert broker.closes == [] and broker.positions[SYM]["position"] == 5
    assert not book and not algo.backend.ledger.shares(SYM)


@pytest.mark.parametrize("module, cls, setup", CLOSES, ids=["orb", "gap", "ttr", "ttr-now"])
def test_what_a_part_filled_stop_left_is_closed(broker, make, module, cls, setup):
    """Its stop sold 6 of 10 and still works; the algo counts the 4 left (ttr after a positions
    read, ORB and gap after a restart). The 6 sold don't make it flat."""
    algo = make(module, cls)
    hold(broker, algo, mine=4, account=4)
    broker.orders[0]["_filled"] = 6
    book, close = setup(algo)
    book[SYM].shares = 4
    asyncio.run(close())
    assert broker.closes == [(SYM, 4)] and SYM not in broker.positions
    assert STOP_ID in broker.cancelled and not book


@pytest.mark.parametrize("slot", ["hard_stop_id", "trailing_id"])
def test_ttr_a_stop_too_small_for_the_position_doesnt_end_it(broker, make, slot):
    """TWS left a stop at 6 of 10 and it filled completely: the other 4 are still held."""
    algo = make(ttr, "TopTradeRateAlgo")
    hold(broker, algo, mine=4, account=4)
    broker.orders[0]["_filled"] = 6
    broker.status[STOP_ID] = "Filled"
    book, close = ttr_close(algo)
    pos = book[SYM]
    pos.hard_stop_id = None
    setattr(pos, slot, STOP_ID)

    async def run():
        await algo._manage_native(pos, 4, 0.0)
        assert pos.shares == 4 and getattr(pos, slot) is None
        await close()

    asyncio.run(run())
    assert broker.closes == [(SYM, 4)] and SYM not in broker.positions and not book


@pytest.mark.parametrize("late", [0, 4])
def test_gap_after_hours_close_asks_only_for_what_the_last_one_left(
    broker, make, monkeypatch, late
):
    """The last close filled 6 of 10, and ``late`` more while it was cancelled; 5 more shares were
    bought by hand and stay."""
    monkeypatch.setattr(gap, "session", lambda now: "EXT")
    algo = make(gap, "GapContinuationAlgo")
    hold(broker, algo, mine=10, account=9 - late)
    book, _ = gap_close(algo)
    monkeypatch.setattr(algo, "_seconds_after_close", lambda: 600)
    pos = book[SYM]
    pos.stop_id, pos.close_id = None, 900
    broker.orders.append(
        {"symbol": SYM, "orderId": 900, "quantity": 10, "_kind": "x", "_filled": 6}
    )
    broker.cancel_ends[900] = ("Filled" if late else "Cancelled", 6 + late)
    asyncio.run(algo._after_close())
    assert broker.closes == ([] if late else [(SYM, 4)])
    assert broker.positions[SYM]["position"] == 5 and 900 in broker.cancelled
    assert algo.backend.ledger.shares(SYM) == 0  # the second close filled the rest
    assert (SYM not in book) if late else (pos.held == 4 and pos.shares == 10)


def test_gap_after_hours_close_still_cancelling_isnt_doubled(broker, make, monkeypatch):
    monkeypatch.setattr(gap, "session", lambda now: "EXT")
    monkeypatch.setattr(client, "CANCEL_CONFIRM_SECONDS", 0)
    algo = make(gap, "GapContinuationAlgo")
    hold(broker, algo, mine=10, account=9)
    book, _ = gap_close(algo)
    monkeypatch.setattr(algo, "_seconds_after_close", lambda: 600)
    book[SYM].close_id = 900
    broker.orders.append(
        {"symbol": SYM, "orderId": 900, "quantity": 10, "_kind": "x", "_filled": 6}
    )
    broker.cancel_ends[900] = ("PendingCancel", 6)
    asyncio.run(algo._after_close())
    assert not broker.closes and book[SYM].close_id == 900


def test_a_stop_smaller_than_the_position_is_no_exit(broker, make):
    algo = make(orb, "OpeningRangeBreakoutAlgo")
    hold(broker, algo, mine=10, account=11)
    broker.orders[0]["_filled"] = 4
    broker.status[STOP_ID] = "Filled"
    assert not asyncio.run(algo.backend.exited(SYM, 10, STOP_ID))
    assert algo.backend.ledger.shares(SYM) == 10


def test_ttr_keeps_a_stop_that_sold_a_part_and_still_works(broker, make):
    algo = make(ttr, "TopTradeRateAlgo")
    hold(broker, algo, mine=4, account=4)
    broker.orders[0]["_filled"] = 6
    book, _ = ttr_close(algo)
    asyncio.run(algo._manage_native(book[SYM], 4, 0.0))
    assert book[SYM].shares == 4 and book[SYM].hard_stop_id == STOP_ID


def test_gap_closes_in_the_day_what_last_nights_close_left(broker, make):
    """It filled 6 of 10. A first try the backend refuses doesn't count those 6 again."""
    algo = make(gap, "GapContinuationAlgo")
    hold(broker, algo, mine=4, account=9)
    book, close = gap_close(algo)
    pos = book[SYM]
    pos.stop_id, pos.close_id = None, 900
    broker.orders.append(
        {"symbol": SYM, "orderId": 900, "quantity": 10, "_kind": "x", "_filled": 6}
    )
    broker.status[900] = "Cancelled"
    broker.close_status[SYM] = 503
    asyncio.run(close())
    assert pos.held == 4 and SYM in book
    broker.close_status.clear()
    asyncio.run(close())
    assert broker.closes == [(SYM, 4)] and broker.positions[SYM]["position"] == 5 and not book


def test_gap_sends_its_market_on_close_order_for_the_rest(broker, make):
    algo = make(gap, "GapContinuationAlgo")
    hold(broker, algo, mine=4, account=4)
    book, _ = gap_close(algo)
    book[SYM].closed, book[SYM].oca_group = 6, "G"
    asyncio.run(algo._send_mocs())
    assert [o["quantity"] for o in broker.orders_of("on-close")] == [4]


def test_gap_a_close_that_couldnt_be_sent_leaves_the_rest_to_the_next(broker, make, monkeypatch):
    """The last close filled 6 of 10 and the next one never reached the backend: counted twice, the 6
    made the 4 left look closed, and they stayed held with no stop and no owner."""
    monkeypatch.setattr(gap, "session", lambda now: "EXT")
    algo = make(gap, "GapContinuationAlgo")
    hold(broker, algo, mine=10, account=4)
    book, _ = gap_close(algo)
    monkeypatch.setattr(algo, "_seconds_after_close", lambda: 600)
    pos = book[SYM]
    pos.stop_id = None
    pos.close_id = algo.backend.close_order[SYM] = 900
    broker.orders.append(
        {"symbol": SYM, "orderId": 900, "quantity": 10, "_kind": "x", "_filled": 6}
    )
    broker.status[900] = "Cancelled"
    send = algo.backend._send_post

    async def unreachable(path, payload=None):
        raise httpx.ConnectError("the backend restarts")

    monkeypatch.setattr(algo.backend, "_send_post", unreachable)
    asyncio.run(algo._after_close())
    assert SYM in book and pos.held == 4 and algo.backend.ledger.shares(SYM) == 4
    monkeypatch.setattr(algo.backend, "_send_post", send)
    asyncio.run(algo._after_close())
    assert broker.closes == [(SYM, 4)] and SYM not in broker.positions


def test_gap_after_hours_close_isnt_sent_again_once_filled(broker, make, monkeypatch):
    monkeypatch.setattr(gap, "session", lambda now: "EXT")
    algo = make(gap, "GapContinuationAlgo")
    hold(broker, algo, mine=10, account=15)
    book, _ = gap_close(algo)
    monkeypatch.setattr(algo, "_seconds_after_close", lambda: 600)
    broker.close_row = {"orderId": 900, "status": "Submitted"}

    async def run():
        await algo._after_close()
        assert broker.closes == [(SYM, 10)] and SYM in book
        broker.orders.append(
            {"symbol": SYM, "orderId": 900, "quantity": 10, "_kind": "x", "_filled": 10}
        )
        broker.status[900] = "Filled"
        await algo._after_close()

    asyncio.run(run())
    assert broker.closes == [(SYM, 10)] and not book


# --- order flow ---


def scalp_exit(broker, make, account, opened=60, fail=False):
    algo = make(ofi, "OrderFlowImbalanceAlgo")
    hold(broker, algo, mine=10, account=account)
    if not account:
        broker.positions.pop(SYM)
    broker.positions_fail = fail
    scalp = ofi.Scalp(SYM, 10, 100.0, NOW - timedelta(seconds=opened), hard_stop_id=STOP_ID)
    algo.active[SYM] = scalp
    asyncio.run(algo._exit(scalp, 99.0, "stop"))
    return algo, scalp


def test_order_flow_doesnt_sell_what_a_flatten_all_sold(broker, make):
    algo, _ = scalp_exit(broker, make, account=0)
    assert SYM not in broker.positions and not broker.orders_of("limit")
    assert not algo.active and algo.daily_pnl == -10.0
    assert STOP_ID in broker.cancelled and not algo.backend.ledger.shares(SYM)


def test_order_flow_sells_what_is_left_of_its_shares(broker, make):
    algo, _ = scalp_exit(broker, make, account=4)
    assert broker.orders_of("limit", "SELL")[0]["quantity"] == 4 and not algo.active


@pytest.mark.parametrize("case", [{"account": 0, "opened": 3}, {"account": 10, "fail": True}])
def test_order_flow_waits_when_it_cant_know(broker, make, case):
    """A fill seconds old may not be listed yet, and a failed read says nothing: the stop stays."""
    algo, scalp = scalp_exit(broker, make, **case)
    assert algo.active and scalp.hard_stop_id == STOP_ID and not broker.cancelled
    assert not broker.orders_of("limit")


# --- an entry's fill ---


def test_shares_filled_while_the_remainder_is_cancelled_count(broker, monkeypatch):
    """IB still says PendingCancel at the first read, and 3 more shares fill after it."""
    monkeypatch.setattr(client, "CANCEL_POLL_SECONDS", 0)
    c = utils.BackendClient(lambda m: None, owner="news")
    c.http = broker.client()
    broker.fill_qty = 4
    real, reads = c.order, []

    async def order(order_id):
        answer = await real(order_id)
        reads.append(order_id)
        if len(reads) > 1:
            return answer
        row = broker.orders[0]
        broker._apply_fill(row, 3)
        row["_filled"] += 3
        return answer | {"status": "PendingCancel"}

    monkeypatch.setattr(c, "order", order)
    result = asyncio.run(c.fill_limit("AAPL", "BUY", 10, 100.0))
    assert result["filled"] == 7 == broker.positions["AAPL"]["position"]
    assert c.ledger.shares("AAPL") == 7


def test_gap_after_hours_close_the_backend_forgot_is_sent_for_what_is_held(
    broker, make, monkeypatch
):
    """The backend restarted since and doesn't know the order: what is still held is closed."""
    monkeypatch.setattr(gap, "session", lambda now: "EXT")
    algo = make(gap, "GapContinuationAlgo")
    hold(broker, algo, mine=10, account=10)
    book, _ = gap_close(algo)
    monkeypatch.setattr(algo, "_seconds_after_close", lambda: 600)
    book[SYM].stop_id, book[SYM].close_id = None, 900
    asyncio.run(algo._after_close())
    assert broker.closes == [(SYM, 10)] and SYM not in broker.positions
