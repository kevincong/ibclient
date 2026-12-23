"""An algo closes its own shares and no more. IB nets an account's shares by symbol: until 2026-12-23
ORB, gap and top trade rate closed the whole position, shares bought by hand included, and order flow
sold shares again that a flatten-all had already sold, which opened a short."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import gap_continuation_algo as gap
import opening_range_breakout_algo as orb
import order_flow_imbalance_algo as ofi
import pytest
import top_trade_rate_algo as ttr
from ib_async import Stock

import utils
import utils.client as client
from app.core.errors import NotFoundError
from app.core.order_tags import ORDER_REF
from app.services.position_service import position_service
from tests.test_close_safety import broker as ib_broker  # noqa: F401
from tests.test_services import FakeTrade, _pos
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
    book, close = setup(algo)
    asyncio.run(close())
    assert broker.closes == [] and broker.positions[SYM]["position"] == 5
    assert not book and not algo.backend.ledger.shares(SYM)


def test_gap_after_hours_close_isnt_sent_again_once_filled(broker, make, monkeypatch):
    monkeypatch.setattr(gap, "session", lambda now: "EXT")
    algo = make(gap, "GapContinuationAlgo")
    hold(broker, algo, mine=10, account=15)
    book, _ = gap_close(algo)
    monkeypatch.setattr(algo, "_seconds_after_close", lambda: 600)

    async def run():
        await algo._after_close()
        assert broker.closes == [(SYM, 10)] and SYM in book
        algo.backend.close_order[SYM] = book[SYM].close_id = 900
        broker.orders.append(
            {"symbol": SYM, "orderId": 900, "quantity": 10, "_kind": "x", "_filled": 10}
        )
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
    assert STOP_ID in broker.cancelled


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
