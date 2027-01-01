"""Shares and orders placed by hand in a symbol an algo also holds stay the user's, after the algo closed
its own shares and when it starts again. IB nets an account's shares by symbol: of 15 with 10 the algo's, its
ledger shrank to the 5 left after its close, and its next run adopted, stopped and sold them."""

import asyncio

import pytest
import soxl_after_fall_algo as sx

import utils.ledger as ledger
from tests.algo_shared.test_close_own_shares import CLOSES, STOP_ID, SYM, hold, make  # noqa: F401
from utils import runtime

ALGOS = [c[:2] for c in CLOSES[:3]]
BY_HAND = [
    {"orderId": 500 + n, "orderType": kind, "symbol": SYM, "action": "SELL", "quantity": 5,
     "auxPrice": 97.0, "limitPrice": 120.0, "orderRef": ref, "status": "PreSubmitted"}
    for n, (kind, ref) in enumerate([("STP", "manual:dashboard"), ("LMT", None), ("MOC", None)])
]  # fmt: skip


@pytest.mark.parametrize("module, cls, setup", CLOSES, ids=["orb", "gap", "ttr", "ttr-now"])
def test_what_its_close_leaves_isnt_the_algos(broker, make, monkeypatch, module, cls, setup):  # noqa: F811
    monkeypatch.setattr(ledger, "OWNED_SETTLE_SECONDS", 0)  # as a minute later
    algo = make(module, cls)
    hold(broker, algo, mine=10, account=15)
    _, close = setup(algo)

    async def run():
        await close()
        return await runtime.still_held(algo)  # what a flatten asks, and a restart adopts

    assert asyncio.run(run()) == {} and broker.positions[SYM]["position"] == 5


@pytest.mark.parametrize("status, owns", [("Filled", 0), ("AlreadyFlat", 0), ("Submitted", 10)])
def test_it_owns_them_until_the_close_has_filled(broker, make, status, owns):  # noqa: F811
    """AlreadyFlat: its stop sold them while it was being cancelled for the close."""
    algo = make(*ALGOS[1])
    hold(broker, algo, mine=10, account=15)
    broker.close_row = {"status": status}
    assert asyncio.run(algo.backend.close_symbol(SYM, 10))
    assert algo.backend.ledger.shares(SYM) == owns


@pytest.mark.parametrize("module, cls", ALGOS, ids=["orb", "gap", "ttr"])
@pytest.mark.parametrize("own", [True, False], ids=["with-its-stop", "without"])
def test_a_restart_takes_over_its_own_orders_only(broker, make, module, cls, own):  # noqa: F811
    algo = make(module, cls)
    hold(broker, algo, mine=10, account=15)
    broker.orders.clear()
    mine = BY_HAND[0] | {"orderId": STOP_ID, "orderRef": algo.backend.headers["X-Order-Ref"]}
    broker.open_orders = [*BY_HAND, *([mine] if own else [])]
    start = getattr(algo, "_reconcile", None) or algo._reconcile_existing_positions
    asyncio.run(start())
    (pos,) = (getattr(algo, "active", None) or algo.active_positions).values()
    ids = {getattr(pos, n, None) for n in ("stop_id", "hard_stop_id", "tp_id", "moc_id")} - {None}
    placed = {o["orderId"] for o in broker.orders_of("stop")}
    assert ids == ({STOP_ID} if own else placed) and len(ids) == 1
    assert broker.cancelled == []


def test_soxl_starts_without_cancelling_an_order_placed_by_hand(broker, monkeypatch):
    monkeypatch.setattr(sx, "CANCEL_CONFIRM_SECONDS", 0.5)
    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()
    row = {"symbol": "SOXL", "action": "SELL", "orderType": "LMT", "status": "Submitted"}
    mine = row | {"orderId": 9, "orderRef": "algo:soxl_soxs"}
    broker.open_orders = [row | {"orderId": 8, "orderRef": "manual:dashboard"}, mine]
    assert asyncio.run(algo._cancel_working_orders("SOXL")) == 1 and broker.cancelled == [9]
