"""Session handling: session boundaries (incl. early closes), top trade
rate's per-session on/off switches (entry/flatten timing across enabled
blocks), software-managed protection outside RTH, the broker <-> software
hand-off at session changes, and early-close timing in the RTH algos."""

import asyncio
from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from app.core.market_calendar import close_shifted, session, session_end

NY = ZoneInfo("America/New_York")


def ny(month, day, hour, minute=0, year=2026):
    return datetime(year, month, day, hour, minute, tzinfo=NY)


# --- calendar ---


@pytest.mark.parametrize(
    "now, name, end",
    [
        (ny(11, 2, 7), "EXT", ny(11, 2, 9, 30)),  # Mon pre-market
        (ny(11, 2, 10), "RTH", ny(11, 2, 16)),
        (ny(11, 2, 17), "EXT", ny(11, 2, 20)),  # after-hours
        (ny(11, 2, 22), "OVERNIGHT", ny(11, 3, 4)),  # Mon night -> Tue 04:00
        (ny(11, 3, 2), "OVERNIGHT", ny(11, 3, 4)),
        (ny(11, 6, 21), "CLOSED", None),  # Friday night: no overnight before Saturday
        (ny(11, 27, 12), "RTH", ny(11, 27, 13)),  # day after Thanksgiving: 13:00 close
        (ny(11, 27, 14), "EXT", ny(11, 27, 17)),  # ...and extended hours end 17:00
        (ny(11, 25, 21), "CLOSED", None),  # night before the Thanksgiving holiday
    ],
)
def test_session_end(now, name, end):
    assert session(now) == name and session_end(now) == end


def test_close_shifted_follows_early_closes():
    assert close_shifted(time(15, 55), ny(11, 2, 10)) == time(15, 55)
    assert close_shifted(time(15, 55), ny(11, 27, 10)) == time(12, 55)
    assert close_shifted(time(15, 30), ny(12, 24, 10)) == time(12, 30)


# --- top trade rate: which sessions it trades, when it stops and flattens ---

# (time, sessions) -> (entries allowed, flatten now)
MATRIX = [
    # RTH only (default): same as before, now with real early closes
    (ny(11, 2, 7), {"RTH"}, False, True),  # pre-market holding -> flatten
    (ny(11, 2, 10), {"RTH"}, True, False),
    (ny(11, 2, 15, 50), {"RTH"}, False, False),  # no-entry window
    (ny(11, 2, 15, 56), {"RTH"}, False, True),
    (ny(11, 27, 12, 50), {"RTH"}, False, False),  # early close: no entries after 12:45
    (ny(11, 27, 12, 56), {"RTH"}, False, True),  # ...and flat by 12:55
    (ny(11, 7, 12), {"RTH"}, False, False),  # Saturday: closed, nothing to do
    # RTH + EXT: one block 04:00-20:00; carries through the 16:00 close
    (ny(11, 2, 7), {"RTH", "EXT"}, True, False),
    (ny(11, 2, 15, 54), {"RTH", "EXT"}, True, False),
    (ny(11, 2, 15, 56), {"RTH", "EXT"}, False, False),  # no entries right before 16:00
    (ny(11, 2, 19, 50), {"RTH", "EXT"}, False, False),
    (ny(11, 2, 19, 56), {"RTH", "EXT"}, False, True),
    (ny(11, 27, 16, 56), {"RTH", "EXT"}, False, True),  # early day: EXT ends 17:00
    (ny(11, 2, 22), {"RTH", "EXT"}, False, True),  # overnight not enabled
    # EXT only: pre-market block ends 09:30, after-hours block ends 20:00
    (ny(11, 2, 9, 26), {"EXT"}, False, True),
    (ny(11, 2, 10), {"EXT"}, False, True),
    # Everything: Mon night carries into Tue; Friday night is a real end
    (ny(11, 2, 22), {"RTH", "EXT", "OVERNIGHT"}, True, False),
    (ny(11, 6, 19, 56), {"RTH", "EXT", "OVERNIGHT"}, False, True),
]


@pytest.mark.parametrize("now, sessions, enter, flatten", MATRIX)
def test_top_trade_rate_session_matrix(monkeypatch, now, sessions, enter, flatten):
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: now)
    monkeypatch.setattr(tt, "SESSIONS", frozenset(sessions))
    algo = tt.TopTradeRateAlgo.__new__(tt.TopTradeRateAlgo)
    assert algo._entries_allowed()[0] is enter
    assert algo._time_to_flatten() is flatten


def test_sessions_env_is_validated():
    import top_trade_rate_algo as tt

    assert tt._parse_sessions("rth, ext") == {"RTH", "EXT"}
    with pytest.raises(SystemExit):
        tt._parse_sessions("RTH,WEEKEND")


# --- outside RTH: software protection ---


def _ttr(broker, monkeypatch, now, sessions):
    import top_trade_rate_algo as tt

    from app.core.orders import routing
    from utils import market_hours

    clock = {"now": now}
    monkeypatch.setattr(tt, "now_ny", lambda: clock["now"])
    # order routing reads the clock too (the overnight venue changed on 2026-12-06): the same one
    monkeypatch.setattr(market_hours, "now_ny", lambda: clock["now"])
    monkeypatch.setattr(routing, "PINNED_VENUE", None)
    monkeypatch.setattr(tt, "SESSIONS", frozenset(sessions))
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    algo._pnl_date = now.date()
    return tt, algo, clock


def _quote(broker, sym, bid, ask=None):
    ask = ask or round(bid + 0.02, 2)
    broker.quotes[sym] = {
        "symbol": sym,
        "bid": bid,
        "ask": ask,
        "last": bid,
        "spread_pct": (ask - bid) / bid,
    }


@pytest.mark.usefixtures("scale_out")
def test_extended_hours_entry_and_software_exits(broker, monkeypatch):
    """Pre-market entry: session-routed marketable limit (outside_rth), no
    broker stop. Then software protection: half sold at +0.5R, trail from
    entry, and the trail exits the runner."""
    _, algo, _ = _ttr(broker, monkeypatch, ny(11, 2, 8), {"EXT", "RTH"})
    _quote(broker, "ABC", 49.99, 50.0)

    async def run():
        assert await algo._open_position("ABC", 10, 50.0, 0.02)
        buy = broker.orders_of("limit", "BUY")[-1]
        assert buy["outside_rth"] is True and buy["exchange"] == "SMART"
        assert not broker.orders_of("stop"), "no broker stop outside RTH"
        pos = algo.active_positions["ABC"]
        r = pos.entry_price * 0.02  # 1R per share
        assert pos.soft and pos.soft_stop == round(pos.entry_price * 0.98, 2)

        # +0.6R: half sold at the bid, stop now trails from entry.
        bid = round(pos.entry_price + 0.6 * r, 2)
        _quote(broker, "ABC", bid)
        broker.positions["ABC"]["marketPrice"] = bid
        await algo.monitor_positions()
        sell = broker.orders_of("limit", "SELL")[-1]
        assert sell["quantity"] == 5 and sell["outside_rth"] is True
        assert pos.shares == 5 and pos.scaled_out and pos.soft_stop >= pos.entry_price

        # Falls back through the trail: the runner is sold, trade journaled.
        _quote(broker, "ABC", round(pos.soft_stop - 0.01, 2))
        broker.positions["ABC"]["marketPrice"] = pos.soft_stop - 0.01
        await algo.monitor_positions()
        assert "ABC" not in algo.active_positions
        assert broker.orders_of("limit", "SELL")[-1]["quantity"] == 5
        await algo.backend.aclose()

    asyncio.run(run())


def test_extended_hours_sizing_spread_gate_and_overnight_venue(broker, monkeypatch):
    tt, algo, _ = _ttr(broker, monkeypatch, ny(11, 2, 22), {"OVERNIGHT"})
    _quote(broker, "WIDE", 50.0, 50.25)  # 0.5% > the 0.3% outside-RTH gate

    async def run():
        assert not await algo._open_position("WIDE", 10, 50.0, 0.02)
        assert algo._in_cooldown("WIDE") and not broker.orders
        _quote(broker, "ABC", 49.99, 50.0)
        assert await algo._open_position("ABC", 10, 50.0, 0.02)
        assert broker.orders_of("limit", "BUY")[-1]["exchange"] == "OVERNIGHT"
        await algo.backend.aclose()

    asyncio.run(run())
    assert tt.EXT_RISK_FACTOR == 0.5  # sizing: _score_candidate scales the dollar risk


def test_protection_hands_over_at_session_changes(broker, monkeypatch):
    """RTH -> after-hours: broker exits are cancelled and the same level is
    held in software. After-hours -> next RTH: a broker stop goes back in."""
    tt, algo, clock = _ttr(broker, monkeypatch, ny(11, 2, 15, 30), {"RTH", "EXT"})
    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder

    async def run():
        pos = tt.ActivePosition(
            "ABC",
            10,
            50.0,
            clock["now"],
            stop_pct=0.02,
            hard_stop_id=70,
            tp_id=71,
            native=True,
            tp_remaining=5,
            breakeven_moved=True,
        )
        algo.active_positions["ABC"] = pos
        broker.positions["ABC"] = {"symbol": "ABC", "position": 10, "marketPrice": 50.3}
        _quote(broker, "ABC", 50.3)

        clock["now"] = ny(11, 2, 16, 5)  # after-hours, still enabled: carry
        await algo.monitor_positions()
        assert {70, 71} <= set(broker.cancelled)
        # break-even after all costs kept: 50 + 2 x $1 / 10 shares + 2 bp
        assert pos.soft and not pos.native and pos.soft_stop == 50.22

        clock["now"] = ny(11, 3, 9, 31)  # next morning's RTH
        # Only the hand-over back to broker protection happens here.
        _quote(broker, "ABC", 50.6)
        broker.positions["ABC"]["marketPrice"] = 50.6
        await algo.monitor_positions()
        stop = broker.orders_of("stop")[-1]
        assert not pos.soft and pos.hard_stop_id == stop["orderId"]
        assert (stop["stop_price"], stop["quantity"]) == (50.22, 10)  # the software level
        await algo.backend.aclose()

    asyncio.run(run())


def test_session_end_flatten_outside_rth_keeps_unfilled_shares(broker, monkeypatch):
    """At the end of the enabled block outside RTH the flatten sells at the
    bid; whatever doesn't fill stays tracked and is retried."""
    tt, algo, _ = _ttr(broker, monkeypatch, ny(11, 2, 19, 57), {"RTH", "EXT"})

    async def run():
        pos = tt.ActivePosition(
            "ABC", 10, 50.0, ny(11, 2, 18), stop_pct=0.02, soft=True, soft_stop=49.0
        )
        algo.active_positions["ABC"] = pos
        broker.positions["ABC"] = {"symbol": "ABC", "position": 10, "marketPrice": 50.1}
        _quote(broker, "ABC", 50.1)
        broker.fill_all = False
        await algo.monitor_positions()
        assert "ABC" in algo.active_positions, "unfilled flatten abandoned the position"
        broker.fill_all = True
        await algo.monitor_positions()
        assert "ABC" not in algo.active_positions and "ABC" not in broker.positions
        sells = broker.orders_of("limit", "SELL")
        assert len(sells) == 2 and all(o["outside_rth"] for o in sells)
        await algo.backend.aclose()

    asyncio.run(run())


# --- early close in the RTH algos ---


@pytest.mark.parametrize(
    "module, cls",
    [
        ("opening_range_breakout_algo", "OpeningRangeBreakoutAlgo"),
        ("vwap_reversion_algo", "VwapReversionAlgo"),
        ("gap_continuation_algo", "GapContinuationAlgo"),
    ],
)
def test_rth_algos_flatten_before_an_early_close(monkeypatch, module, cls):
    mod = __import__(module)
    algo = getattr(mod, cls).__new__(getattr(mod, cls))
    for now, expected in [
        (ny(11, 27, 12, 56), True),  # 13:00 close: flatten window 12:55-13:00
        (ny(11, 27, 15, 56), False),  # the old fixed 15:55 window is after the close
        (ny(11, 2, 15, 56), True),  # normal day unchanged
    ]:
        monkeypatch.setattr(mod, "now_ny", lambda now=now: now)
        assert algo._time_to_flatten() is expected, (module, now)


def test_a_refused_close_at_the_end_of_the_session_is_sent_again(broker, monkeypatch):
    """15:55: the position stays the algo's until its close went out."""
    tt, algo, _ = _ttr(broker, monkeypatch, ny(11, 2, 15, 57), {"RTH"})

    async def run():
        algo.active_positions["ABC"] = tt.ActivePosition(
            "ABC", 10, 50.0, ny(11, 2, 15), stop_pct=0.02
        )
        broker.positions["ABC"] = {"symbol": "ABC", "position": 10, "marketPrice": 50.1}
        algo.backend.ledger.add("ABC", 10)
        _quote(broker, "ABC", 50.1)
        broker.close_status["ABC"] = 503
        await algo.monitor_positions()
        assert "ABC" in algo.active_positions and broker.closes == []
        broker.close_status.clear()
        await algo.monitor_positions()
        assert "ABC" not in algo.active_positions and len(broker.closes) == 1
        await algo.backend.aclose()

    asyncio.run(run())
