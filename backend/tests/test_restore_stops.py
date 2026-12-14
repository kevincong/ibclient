"""Stops put back when Stop & flatten gives up: ``BackendClient.protect`` keeps a stop still working
or places one for what it doesn't cover, never more; each algo's ``restore_stops`` uses its own stop level."""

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


def _protect(broker, *args, owner="orb", **kwargs):
    async def run():
        c = _client(broker, owner)
        try:
            return await c.protect(*args, **kwargs)
        finally:
            await c.aclose()

    return asyncio.run(run())


def _stop_row(oid, status="Submitted", ref="algo:orb", action="SELL", kind="STP", qty=10, filled=0):
    return {"orderId": oid, "symbol": "NVDA", "action": action, "orderType": kind, "orderRef": ref,
            "status": status, "auxPrice": 170.0, "quantity": qty, "filled": filled,
            "remaining": qty - filled}  # fmt: skip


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
    assert _protect(broker, "NVDA", 10, 170.5, "SELL") == "existing STP 41 (10)"
    assert not broker.orders_of("stop")


def test_protect_keeps_its_own_working_trail(broker):
    broker.open_orders = [_stop_row(42, kind="TRAIL")]
    assert _protect(broker, "NVDA", 10, 170.5, "SELL") == "existing TRAIL 42 (10)"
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
                           "orderRef": "algo:vwap_reversion", "status": "Submitted", "quantity": 3,
                           "filled": 0, "remaining": 3}]  # fmt: skip

    async def run():
        got = await algo.restore_stops({"SPY": 3})
        await algo.backend.aclose()
        return got

    assert asyncio.run(run()) == {"SPY": "existing STP 9 (3)"}
    assert not broker.orders_of("stop")  # never a second stop next to the working one


def test_a_part_filled_stop_covers_only_its_remainder(broker):
    """A stop that sold 6 of 10 covers 4: the 6 shares still held get a stop of their own, so the
    two together never sell more than is held."""
    broker.open_orders = [_stop_row(46, qty=10, filled=6)]
    got = _protect(broker, "NVDA", 10, 170.5, "SELL")
    (stop,) = broker.orders_of("stop")
    assert stop["quantity"] == 6
    assert got == f"existing STP 46 (4) + stop {stop['orderId']} @ 170.50 for 6"


def test_a_stop_covering_what_is_held_after_its_partial_fill_is_enough(broker):
    """10 shares, a stop part-filled 6 of 10: 4 are held and its 4 left cover them."""
    broker.open_orders = [_stop_row(47, qty=10, filled=6)]
    assert _protect(broker, "NVDA", 4, 170.5, "SELL") == "existing STP 47 (4)"
    assert not broker.orders_of("stop")


def test_protect_passes_stop_settings_through(broker):
    _protect(broker, "NVDA", 10, 170.5, "SELL", tif="GTC", limit_price=167.0, outside_rth=True)
    (stop,) = broker.orders_of("stop")
    assert (stop["tif"], stop["limit_price"], stop["outside_rth"]) == ("GTC", 167.0, True)


def _restore(algo, held):
    async def run():
        try:
            return await algo.restore_stops(held)
        finally:
            await algo.backend.aclose()

    return asyncio.run(run())


def test_ttr_restores_a_shorts_break_even_stop_as_a_buy(broker, monkeypatch):
    import top_trade_rate_algo as ttr

    monkeypatch.setattr(ttr, "now_ny", lambda: NOW)
    algo = ttr.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    pos = ttr.ActivePosition(symbol="AMD", shares=20, entry_price=150.0, entry_time=NOW, side=-1)
    pos.breakeven_moved = True
    algo.active_positions["AMD"] = pos
    algo.active_positions["MU"] = ttr.ActivePosition(symbol="MU", shares=5, entry_price=90.0,
                                                     entry_time=NOW)  # fmt: skip
    got = _restore(algo, {"AMD": -20, "MU": -5})  # MU: held the other way, not its position
    (stop,) = broker.orders_of("stop")
    assert (stop["symbol"], stop["action"], stop["quantity"]) == ("AMD", "BUY", 20)
    assert stop["stop_price"] == pos.breakeven_level() < 150.0
    assert got["AMD"] and got["MU"] is None


def test_ttr_restores_the_vol_scaled_stop_before_break_even(broker, monkeypatch):
    import top_trade_rate_algo as ttr

    monkeypatch.setattr(ttr, "now_ny", lambda: NOW)
    algo = ttr.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    pos = ttr.ActivePosition(
        symbol="AMD", shares=20, entry_price=150.0, entry_time=NOW, stop_pct=0.01
    )
    algo.active_positions["AMD"] = pos
    _restore(algo, {"AMD": 20})
    (stop,) = broker.orders_of("stop")
    assert (stop["action"], stop["quantity"], stop["stop_price"]) == ("SELL", 20, 148.5)


def test_ofi_restores_its_disaster_stop(broker, monkeypatch):
    import order_flow_imbalance_algo as ofi

    monkeypatch.setattr(ofi, "now_ny", lambda: NOW)
    algo = ofi.OrderFlowImbalanceAlgo()
    algo.backend.http = broker.client()
    algo.active["SPY"] = ofi.Scalp(symbol="SPY", shares=30, entry_price=600.0, entry_time=NOW)
    got = _restore(algo, {"SPY": 30})
    (stop,) = broker.orders_of("stop")
    assert (stop["action"], stop["quantity"], stop["stop_price"]) == (
        "SELL",
        30,
        round(600.0 * (1 - ofi.DISASTER_STOP_PCT), 2),
    )
    assert got["SPY"]


def test_soxl_restores_a_gtc_stop_limit_at_the_software_stop_when_the_disaster_stop_is_off(
    broker, monkeypatch
):
    import soxl_soxs_momentum_algo as soxl

    monkeypatch.setattr(soxl, "DISASTER_STOP_PCT", 0.0)
    algo = soxl.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()

    async def holding():
        return soxl.Holding("SOXL", 50, 40.0)

    monkeypatch.setattr(algo, "_current_holding", holding)
    got = _restore(algo, {"SOXL": 50})
    (stop,) = broker.orders_of("stop")
    level = round(40.0 * (1 - soxl.STOP_LOSS_PCT), 2)
    assert (stop["quantity"], stop["stop_price"], stop["tif"], stop["outside_rth"]) == (
        50,
        level,
        "GTC",
        True,
    )
    assert stop["limit_price"] == round(level * (1 - soxl.DISASTER_LIMIT_PCT), 2)
    assert got["SOXL"]


def test_news_restores_the_locked_floor_once_profit_is_locked(broker, monkeypatch):
    import news_sentiment_algo as news

    monkeypatch.setattr(news, "now_ny", lambda: NOW)
    algo = news.NewsSentimentAlgo()
    algo.backend.http = broker.client()
    pos = news.ActivePosition(symbol="NVDA", shares=10, entry_price=170.0, entry_time=NOW, high_water=176.0,
                              profit_locked=True)  # fmt: skip
    algo.active["NVDA"] = pos
    algo.active["AMD"] = news.ActivePosition(
        symbol="AMD", shares=5, entry_price=150.0, entry_time=NOW
    )
    _restore(algo, {"NVDA": 10, "AMD": 5})
    stops = {s["symbol"]: s["stop_price"] for s in broker.orders_of("stop")}
    assert stops == {"NVDA": round(pos.floor, 2), "AMD": round(150.0 * (1 - news.STOP_LOSS_PCT), 2)}
    assert stops["NVDA"] >= 173.0  # never below the $3 lock
