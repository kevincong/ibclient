"""Stops put back when Stop & flatten gives up: ``BackendClient.protect`` keeps a stop still working
or places one, never a second; ORB / gap / VWAP ``restore_stops`` use each one's own stop level."""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 14, 15, 0, tzinfo=NY)


def _client(broker, owner="orb"):
    from utils import BackendClient

    c = BackendClient(log=lambda m: None, owner=owner)
    c.http = broker.client()
    return c


def _protect(broker, *args, owner="orb"):
    async def run():
        c = _client(broker, owner)
        try:
            return await c.protect(*args)
        finally:
            await c.aclose()

    return asyncio.run(run())


def _stop_row(oid, status="Submitted", ref="algo:orb", action="SELL", kind="STP"):
    return {"orderId": oid, "symbol": "NVDA", "action": action, "orderType": kind,
            "orderRef": ref, "status": status, "auxPrice": 170.0}  # fmt: skip


def test_protect_places_a_stop_when_none_works(broker):
    got = _protect(broker, "NVDA", 10, 170.5, "SELL")
    (stop,) = broker.orders_of("stop")
    assert (stop["symbol"], stop["action"], stop["quantity"], stop["stop_price"]) == (
        "NVDA",
        "SELL",
        10,
        170.5,
    )
    assert got == f"stop {stop['orderId']} @ 170.50"


def test_protect_keeps_its_own_working_stop_and_places_none(broker):
    broker.open_orders = [_stop_row(41)]
    assert _protect(broker, "NVDA", 10, 170.5, "SELL") == "existing STP 41"
    assert not broker.orders_of("stop")


def test_protect_keeps_its_own_working_trail(broker):
    broker.open_orders = [_stop_row(42, kind="TRAIL")]
    assert _protect(broker, "NVDA", 10, 170.5, "SELL") == "existing TRAIL 42"
    assert not broker.orders_of("stop")


def test_a_stop_being_cancelled_or_another_owners_does_not_count(broker):
    broker.open_orders = [_stop_row(43, status="PendingCancel"), _stop_row(44, ref="algo:gap"),
                          _stop_row(45, action="BUY")]  # fmt: skip
    _protect(broker, "NVDA", 10, 170.5, "SELL")
    assert len(broker.orders_of("stop")) == 1


def test_unreadable_open_orders_place_nothing(broker):
    broker.open_orders_fail = 1
    assert _protect(broker, "NVDA", 10, 170.5, "SELL") is None
    assert not broker.orders_of("stop")


def test_orb_restores_the_break_even_stop_once_ratcheted(broker, monkeypatch):
    import opening_range_breakout_algo as orb

    monkeypatch.setattr(orb, "now_ny", lambda: NOW)
    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()
    pos = orb.ActivePosition(symbol="NVDA", shares=10, entry_price=170.0, stop_price=168.0,
                             entry_time=NOW)  # fmt: skip
    pos.breakeven_moved, pos.breakeven_price = True, 170.4
    algo.active["NVDA"] = pos

    async def run():
        got = await algo.restore_stops({"NVDA": 10, "AMD": 5})  # AMD: not one of its positions
        await algo.backend.aclose()
        return got

    got = asyncio.run(run())
    (stop,) = broker.orders_of("stop")
    assert (stop["symbol"], stop["action"], stop["quantity"], stop["stop_price"]) == (
        "NVDA",
        "SELL",
        10,
        170.4,
    )
    assert got["NVDA"] and got["AMD"] is None


def test_gap_restores_a_shorts_stop_as_a_buy(broker, monkeypatch):
    import gap_continuation_algo as gap

    monkeypatch.setattr(gap, "now_ny", lambda: NOW)
    algo = gap.GapContinuationAlgo()
    algo.backend.http = broker.client()
    algo.active["TSLA"] = gap.ActivePosition(symbol="TSLA", side=-1, shares=4, entry_price=400.0,
                                             stop_price=412.0, entry_time=NOW)  # fmt: skip

    async def run():
        got = await algo.restore_stops({"TSLA": -4})
        await algo.backend.aclose()
        return got

    got = asyncio.run(run())
    (stop,) = broker.orders_of("stop")
    assert (stop["action"], stop["quantity"], stop["stop_price"]) == ("BUY", 4, 412.0)
    assert got["TSLA"]


def test_vwap_keeps_the_stop_its_failed_exit_re_armed(broker, monkeypatch):
    import vwap_reversion_algo as vwap

    monkeypatch.setattr(vwap, "now_ny", lambda: NOW)
    algo = vwap.VwapReversionAlgo()
    algo.backend.http = broker.client()
    algo.active["SPY"] = vwap.ActivePosition(symbol="SPY", shares=3, entry_price=600.0, target_price=603.0,
                                             stop_price=595.0, entry_time=NOW)  # fmt: skip
    broker.open_orders = [{"orderId": 9, "symbol": "SPY", "action": "SELL", "orderType": "STP",
                           "orderRef": "algo:vwap_reversion", "status": "Submitted"}]  # fmt: skip

    async def run():
        got = await algo.restore_stops({"SPY": 3})
        await algo.backend.aclose()
        return got

    assert asyncio.run(run()) == {"SPY": "existing STP 9"}
    assert not broker.orders_of("stop")  # never a second stop next to the working one
