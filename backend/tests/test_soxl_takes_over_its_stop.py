"""SOXL/SOXS at a start: its disaster stop, good till cancelled, may still work from the last run. It cancelled
that one and placed another; with the order list unreadable or the cancel lost, both worked."""

import asyncio

import pytest

from tests.test_algos import _soxl_with_disaster_stop
from utils import BackendClient

OLD = 7


@pytest.fixture
def start(broker, monkeypatch):
    """``start(held, stop)``: the algo after a start and one look at its stop. ``held`` / ``stop``: (symbol, shares)."""
    _, algo = _soxl_with_disaster_stop(broker, monkeypatch)
    monkeypatch.setattr("utils.client.OPEN_ORDERS_PAUSE", 0)
    broker.quotes["SOXS"] = broker.quotes["SOXL"] | {"symbol": "SOXS"}

    def make(held, stop, kind="STP LMT", ref="algo:soxl_soxs", lost=False):
        if held:
            symbol, shares = held
            algo.backend.ledger.add(symbol, shares)
            row = {"symbol": symbol, "position": shares, "avgCost": 30.0, "marketPrice": 30.0}
            broker.positions[symbol] = row
        broker.orders.append(
            {"orderId": OLD, "symbol": stop[0], "quantity": stop[1], "_kind": "old"}
        )
        broker.open_orders = [
            {"orderId": OLD, "symbol": stop[0], "action": "SELL", "quantity": stop[1],
             "orderType": kind, "status": "PreSubmitted", "orderRef": ref}
        ]  # fmt: skip
        if lost:  # its cancel never gets through
            broker.cancel_ends[OLD] = ("PreSubmitted", 0)

        async def run():
            await algo._take_over_orders(await algo.backend.owned_positions_answered())
            await algo._ensure_disaster_stop(await algo._current_holding())

        asyncio.run(run())
        return algo

    return make


def placed(broker):
    return [(o["symbol"], o["quantity"]) for o in broker.orders_of("stop")]


@pytest.mark.parametrize("unreadable", [0, 2])
def test_a_working_stop_is_kept(broker, start, unreadable):
    broker.open_orders_fail = unreadable
    algo = start(("SOXL", 31), ("SOXL", 31))
    assert algo._dstop["id"] == OLD and placed(broker) == [] and broker.cancelled == []


@pytest.mark.parametrize("stop", [("SOXL", 40), ("SOXS", 31)], ids=["size", "symbol"])
def test_one_that_no_longer_fits_is_replaced(broker, start, stop):
    algo = start(("SOXL", 31), stop)
    assert OLD in broker.cancelled and placed(broker) == [("SOXL", 31)] and algo._dstop["id"] != OLD


def test_of_two_it_keeps_the_one_of_what_it_holds(broker, start, monkeypatch):
    real = BackendClient.open_orders_answered

    async def with_another(self):
        (old,) = await real(self)
        return [old | {"orderId": 8, "symbol": "SOXS"}, old]

    monkeypatch.setattr(BackendClient, "open_orders_answered", with_another)
    algo = start(("SOXL", 31), ("SOXL", 31))
    assert algo._dstop["id"] == OLD and broker.cancelled == [8] and placed(broker) == []


@pytest.mark.parametrize("held", [("SOXL", 31), None], ids=["held", "flat"])
def test_no_second_one_until_the_old_one_has_ended(broker, start, held):
    """A cancel that didn't get through is sent again with the next cycle."""
    algo = start(held, ("SOXS", 31), lost=True)
    assert OLD in broker.cancelled and placed(broker) == [] and algo._dstop["id"] == OLD


@pytest.mark.parametrize(
    "other", [{"kind": "LMT"}, {"ref": "manual:dashboard"}], ids=["limit", "by-hand"]
)
def test_only_its_own_stop_is_taken_over(broker, start, other):
    start(("SOXL", 31), ("SOXL", 31), **other)
    assert placed(broker) == [("SOXL", 31)]
    assert (OLD in broker.cancelled) is ("kind" in other)  # its own old limit goes, not one by hand
