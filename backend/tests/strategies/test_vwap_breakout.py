"""The VWAP algo's rule since 2026-12-25: with the move out of the usual range for the time of day, stop at VWAP.

A made-up month behind it: every session opens at 100 and is 1% away from that at every half hour, so the usual range
on a day that opens at 100 after a close of 101 is 99.00 .. 102.01."""

import asyncio
from datetime import date, datetime, time, timedelta

import pytest
import vwap_breakout_algo as vwap

import utils.client as client
from utils.market_hours import NY

FAKE_NOW = datetime(2026, 7, 8, 13, 0, tzinfo=NY)  # a Wednesday
SYM, TODAY = "IVV", FAKE_NOW.date()


def bar(when, close, open_=None, volume=1000):
    open_ = close if open_ is None else open_
    row = {"date": str(when), "open": open_, "high": max(open_, close), "low": min(open_, close)}
    return row | {"close": close, "volume": volume}


def month(sessions=20, until=time(15, 30), move=1.01):
    """30-minute bars of the ``sessions`` days before today (every day counts as a session here)."""
    out = []
    for back in range(sessions, 0, -1):
        at = datetime.combine(TODAY - timedelta(days=back), time(9, 30), FAKE_NOW.tzinfo)
        while at.time() <= until:
            out.append(bar(at, 100 * move, 100 if at.time() == time(9, 30) else 100 * move))
            at += timedelta(minutes=30)
    return out


def minutes(upto, path):
    """Today's 1-minute bars before ``upto``: open 100, then ``path(minute)`` = the close."""
    start = FAKE_NOW.replace(hour=9, minute=30, second=0, microsecond=0)
    n = int((upto - start).total_seconds() // 60)
    return [bar(start + timedelta(minutes=i), path(i), 100.0 if i == 0 else None) for i in range(n)]


class Desk:
    """The algo on the mock broker; ``at(h, m, price)`` runs one cycle then, the day's path so far ``self.path``."""

    def __init__(self, broker, monkeypatch):
        self.broker, self.now, self.lines = broker, FAKE_NOW, []
        self.path, self.rows30, self.asked = lambda i: 100.0, month(), []
        self.extra = {}
        monkeypatch.setattr(vwap, "SYMBOLS", [SYM])
        monkeypatch.setattr(vwap, "now_ny", lambda: self.now)
        monkeypatch.setattr(vwap, "log", self.lines.append)
        monkeypatch.setattr(client, "CANCEL_CONFIRM_SECONDS", 0.02)
        monkeypatch.setattr(client, "CANCEL_POLL_SECONDS", 0.01)
        self.algo = vwap.VwapReversionAlgo()
        self.algo.backend.http = broker.client()

        async def history(symbol, size, duration, use_rth):
            assert use_rth
            self.asked.append(size)
            if size == "30 mins":
                return self.rows30
            now = self.now.replace(second=0, microsecond=0) + timedelta(minutes=1)
            return minutes(now, self.path)  # the minute now running included, as IB sends it

        monkeypatch.setattr(self.algo.backend, "history", history)

    def price(self, last):
        row = {
            "symbol": SYM,
            "bid": last - 0.01,
            "ask": last + 0.01,
            "last": last,
            "spread_pct": 0.0002,
        }
        self.broker.quotes[SYM] = row
        if SYM in self.broker.positions:
            self.broker.positions[SYM]["marketPrice"] = last

    def at(self, hour, minute, last, second=5):
        self.now = FAKE_NOW.replace(hour=hour, minute=minute, second=second, microsecond=0)
        self.price(last)
        self.algo.backend._data_checked_at = float("-inf")
        asyncio.run(self.algo._cycle())
        return self.algo.active.get(SYM)


@pytest.fixture
def desk(broker, monkeypatch):
    return Desk(broker, monkeypatch)


# ---- the rule


def test_the_usual_move_is_the_mean_of_the_last_14_sessions_before_today():
    rows = month(sessions=16)
    for row in rows[: 2 * 13]:  # the two oldest sessions don't count
        row["close"] = 150.0
    rows.append(bar(datetime.combine(TODAY, time(9, 30), FAKE_NOW.tzinfo), 130.0, 100.0))
    usual, prev = vwap.usual_moves(rows, TODAY)
    assert usual[time(10, 0)] == pytest.approx(0.01) and prev == 101.0
    assert min(usual) == time(10, 0) and max(usual) == time(16, 0) and len(usual) == 13


def test_a_time_of_day_with_too_few_sessions_has_no_usual_move():
    rows = month(sessions=14)
    half_day = [
        r for r in rows if str(TODAY - timedelta(days=3)) in r["date"] and "T" not in r["date"]
    ]
    for row in half_day[7:]:  # closed at 13:00
        rows.remove(row)
    usual, _ = vwap.usual_moves(rows, TODAY)
    assert time(13, 0) in usual and time(13, 30) not in usual
    assert vwap.usual_moves(month(sessions=13), TODAY) == ({}, 101.0)
    assert vwap.usual_moves([], TODAY) == ({}, None)


def test_a_look_uses_only_minutes_that_have_ended():
    at = FAKE_NOW.replace(hour=10, minute=0, second=0, microsecond=0)
    rows = minutes(at, lambda i: 100.0 + i * 0.1)
    look = vwap.look_at(rows, at, 0.01, 101.0)
    assert look.close == pytest.approx(102.9) and (look.up, look.down) == pytest.approx(
        (102.01, 99.0)
    )
    typical = [
        (max(r["open"], r["close"]) + min(r["open"], r["close"]) + r["close"]) / 3 for r in rows
    ]
    assert look.vwap == pytest.approx(sum(typical) / 30)
    running = [*rows, bar(at, 50.0, volume=10**9)]  # the 10:00 minute has only begun
    assert vwap.look_at(running, at, 0.01, 101.0) == look
    assert vwap.look_at(rows[:-1], at, 0.01, 101.0) is None, "09:59 isn't there yet"
    assert vwap.look_at([], at, 0.01, 101.0) is None


@pytest.mark.parametrize(
    ("close", "average", "side"),
    [(103, 101, 1), (103, 104, 0), (101, 100, 0), (98, 100, -1), (98, 97, 0), (102.0, 100, 0)],
)
def test_it_goes_with_the_move_only_outside_the_range_and_on_vwaps_side(close, average, side):
    assert vwap.Look(close, average, up=102.0, down=99.0).side == side


# ---- a day


def test_a_long_from_its_entry_to_the_stop_that_follows_vwap_and_the_close(desk):
    desk.path = lambda i: 100.0 + i * 0.1  # 102.9 at 10:00: above 102.01
    pos = desk.at(10, 0, 102.9)
    (entry,) = desk.broker.orders_of("limit", "BUY")
    (stop,) = desk.broker.orders_of("stop", "SELL")
    assert (pos.side, pos.shares) == (1, int(5000 // entry["limit_price"]))
    assert stop["stop_price"] == pos.stop_price == pytest.approx(101.45, abs=0.02)  # VWAP

    desk.at(10, 1, 103.0)
    assert len(desk.broker.orders_of("stop")) == 1, "nothing moves between two looks"
    desk.at(10, 30, 105.9)
    stops = desk.broker.orders_of("stop", "SELL")
    assert len(stops) == 2 and stops[-1]["stop_price"] > stops[0]["stop_price"]
    assert (
        desk.broker.cancelled == [stops[0]["orderId"]] and pos.hard_stop_id == stops[1]["orderId"]
    )
    assert stops[1]["quantity"] == pos.shares and pos.stop_price == stops[1]["stop_price"]

    assert desk.at(15, 55, 106.0) is None
    (out,) = desk.broker.orders_of("limit", "SELL")
    assert out["quantity"] == pos.shares and out["limit_price"] < 106.0
    assert desk.broker.cancelled[-1] == stops[1]["orderId"] and desk.algo.daily_pnl > 0


def test_a_short_is_its_mirror_image(desk):
    desk.path = lambda i: 100.0 - i * 0.1
    pos = desk.at(10, 0, 97.1)
    (stop,) = desk.broker.orders_of("stop", "BUY")
    assert pos.side == -1 and stop["stop_price"] == pytest.approx(98.55, abs=0.02)
    assert desk.algo.backend.ledger.shares(SYM) == -pos.shares
    desk.at(10, 30, 94.1)
    assert desk.broker.orders_of("stop", "BUY")[-1]["stop_price"] < stop["stop_price"]
    assert desk.at(15, 55, 94.0) is None
    out = desk.broker.orders_of("limit", "BUY")[-1]
    assert out["quantity"] == pos.shares and out["limit_price"] > 94.0
    assert desk.algo.backend.ledger.shares(SYM) == 0 and desk.algo.daily_pnl > 0


def test_the_stop_never_moves_away_and_a_close_past_it_ends_the_trade(desk):
    desk.path = lambda i: 100.0 + min(i, 29) * 0.1
    pos = desk.at(10, 0, 102.9)
    pos.stop_price = 102.5  # tighter than VWAP will be
    desk.at(10, 30, 102.9)
    assert pos.stop_price == 102.5 and len(desk.broker.orders_of("stop")) == 1
    desk.path = lambda i: 100.0 + min(i, 29) * 0.1 if i < 80 else 102.4
    assert desk.at(11, 0, 102.4) is None
    assert "(vwap)" in desk.lines[-1] and desk.broker.orders_of("limit", "SELL")


def test_the_look_that_closes_a_trade_opens_none_the_next_may(desk):
    desk.path = lambda i: 100.0 + i * 0.1
    desk.at(10, 0, 102.9)
    desk.path = lambda i: (
        100.0 + i * 0.1 if i < 30 else 90.0
    )  # through VWAP and out below the range
    assert desk.at(10, 30, 90.0) is None and not desk.broker.orders_of("limit", "BUY")[1:]
    assert desk.at(10, 31, 90.0) is None, "the look is done"
    desk.algo.daily_pnl = 0.0  # so large a loss would end the day
    assert desk.at(11, 0, 90.0).side == -1


def test_a_look_is_done_once_and_retried_only_inside_its_window(desk):
    desk.rows30 = []  # IB doesn't answer
    desk.path = lambda i: 100.0 + i * 0.1
    assert desk.at(10, 0, 102.9, second=2) is None and desk.asked == [], (
        "too early: 09:59 may still change"
    )
    assert desk.at(10, 0, 102.9) is None and desk.asked == ["30 mins"]
    desk.rows30 = month()
    assert desk.at(10, 2, 102.9) is not None
    asked = len(desk.asked)
    desk.at(10, 2, 102.9, second=50)
    assert len(desk.asked) == asked, "done: not read again"
    del desk.algo.active[SYM]
    desk.broker.positions.clear()
    desk.path = lambda i: 100.0 + i * 0.1
    assert desk.at(10, 34, 106.0) is None and len(desk.asked) == asked, "10:30 is over"


@pytest.mark.parametrize(
    ("hour", "minute", "day", "look", "enters"),
    [
        (9, 30, 8, False, False), (10, 0, 8, True, True), (10, 15, 8, False, False), (15, 0, 8, True, True),
        (15, 30, 8, True, False), (16, 0, 8, False, False),
    ],
)  # fmt: skip
def test_the_times_of_the_looks(desk, hour, minute, day, look, enters):
    desk.now = FAKE_NOW.replace(hour=hour, minute=minute, second=5)
    at = desk.algo._due_look()
    assert (at is not None) is look
    assert not look or desk.algo._may_enter(at) is enters


def test_the_looks_move_with_an_early_close(desk):
    def due(hour, minute):
        desk.now = datetime(
            2026, 11, 27, hour, minute, 5, tzinfo=FAKE_NOW.tzinfo
        )  # closes at 13:00
        at = desk.algo._due_look()
        return at is not None and desk.algo._may_enter(at)

    assert due(12, 0) and not due(12, 30)
    assert desk.algo._due_look() is not None and not due(13, 0) and desk.algo._due_look() is None


def test_no_new_trade_past_the_days_loss_limit_or_beside_somebodys_shares(desk):
    desk.path = lambda i: 100.0 + i * 0.1
    desk.now = FAKE_NOW.replace(hour=10, minute=0, second=5)
    desk.algo._reset_day_if_needed()
    desk.algo.daily_pnl = vwap.DAILY_LOSS_LIMIT
    assert desk.at(10, 0, 102.9) is None
    desk.algo.daily_pnl = 0.0
    desk.broker.positions[SYM] = {
        "symbol": SYM,
        "position": 3,
        "avgCost": 100.0,
        "marketPrice": 105.9,
    }
    assert desk.at(10, 30, 105.9) is None and not desk.broker.orders


def test_a_look_without_a_trade_says_why_once(desk):
    desk.path = lambda i: 100.0
    desk.at(10, 0, 100.0)
    said = [x for x in desk.lines if "skipped" in x]
    assert said == [
        "[IVV] entry skipped: 100.00 is not past its usual range 99.00..102.01 and VWAP 100.00"
    ]
    desk.at(10, 1, 100.0)
    assert [x for x in desk.lines if "skipped" in x] == said
    desk.path = lambda i: 100.0 + i * 0.1
    desk.broker.data_live = False
    assert desk.at(10, 30, 105.9) is None and "market data not live" in desk.lines[-1]


def test_no_trade_when_the_price_is_back_at_vwap_or_there_is_no_quote(desk):
    desk.path = lambda i: 100.0 + i * 0.1
    assert desk.at(10, 0, 101.0) is None and "already back at VWAP" in desk.lines[-1]
    desk.now = FAKE_NOW.replace(hour=10, minute=30, second=5)
    desk.broker.quotes[SYM] = {
        "symbol": SYM,
        "bid": None,
        "ask": None,
        "last": 105.9,
        "spread_pct": None,
    }
    desk.algo.backend._data_checked_at = float("-inf")
    asyncio.run(desk.algo._cycle())
    assert not desk.broker.orders and "no live bid/ask" in desk.lines[-1]


def test_a_look_that_fails_doesnt_end_the_cycle(desk, monkeypatch):
    async def broken(symbol, at):
        raise RuntimeError("bad bars")

    monkeypatch.setattr(desk.algo, "_look", broken)
    assert desk.at(10, 0, 102.9) is None and "look error: bad bars" in desk.lines[-1]


# ---- the stop, when things go wrong


@pytest.fixture
def long(desk):
    desk.path = lambda i: 100.0 + i * 0.1
    pos = desk.at(10, 0, 102.9)
    pos.entry_time -= timedelta(minutes=5)
    return pos


def test_a_refused_new_stop_puts_the_old_one_back_and_none_at_all_is_retried(
    desk, long, monkeypatch
):
    old, place = long.stop_price, desk.algo.backend.place_stop
    asked = []

    async def refused(symbol, shares, level, action):
        asked.append(level)

    monkeypatch.setattr(desk.algo.backend, "place_stop", refused)
    desk.at(10, 30, 105.9)
    assert long.hard_stop_id is None and long.stop_price == old and "stop error" in desk.lines[-1]
    assert asked[0] > old and asked[1:] == [old]
    monkeypatch.setattr(desk.algo.backend, "place_stop", place)
    desk.at(10, 31, 105.9)
    stop = desk.broker.orders_of("stop", "SELL")[-1]
    assert long.hard_stop_id == stop["orderId"] and stop["stop_price"] == old


def test_nothing_replaces_a_stop_that_may_still_work(desk, long):
    first, level = long.hard_stop_id, long.stop_price
    desk.broker.cancel_ends[first] = ("PendingCancel", 0)
    desk.at(10, 30, 105.9)
    assert (long.hard_stop_id, long.stop_price) == (first, level)
    assert len(desk.broker.orders_of("stop")) == 1


def test_a_stop_that_filled_while_it_was_moved_is_booked_and_never_closed_again(desk, long):
    """The account's positions still show the shares (they lag a fill): nothing is sold or protected."""
    desk.broker.cancel_ends[long.hard_stop_id] = ("Filled", long.shares)
    desk.at(10, 30, 105.9)
    assert long.stopped and SYM in desk.algo.active
    assert asyncio.run(desk.algo._close_position(long, "eod-flatten")) is False
    assert desk.at(10, 31, 105.9) is None and "(stop)" in desk.lines[-1]
    assert not desk.broker.orders_of("limit", "SELL") and len(desk.broker.orders_of("stop")) == 1


def test_an_exit_that_only_partly_fills_goes_on_until_flat(desk, long):
    shares = long.shares
    desk.path = lambda i: 100.0 + i * 0.1 if i < 30 else 95.0
    desk.broker.fill_qty = 10
    desk.at(10, 30, 95.0)
    assert long.shares == shares - 10 and long.closing == "vwap"
    assert desk.broker.orders_of("stop", "SELL")[-1]["quantity"] == shares - 10
    desk.broker.fill_qty = None
    assert desk.at(10, 31, 95.0) is None, "no need to wait for the next look"


def test_a_short_taken_over_after_a_restart_gets_its_stop_at_vwap(desk):
    desk.path = lambda i: 100.0 - i * 0.1
    desk.now = FAKE_NOW.replace(hour=10, minute=10, second=5)
    desk.algo.backend.ledger.add(SYM, -40)
    desk.broker.positions[SYM] = {
        "symbol": SYM,
        "position": -40,
        "avgCost": 97.1,
        "marketPrice": 96.0,
    }
    asyncio.run(desk.algo._reconcile())
    pos = desk.algo.active[SYM]
    (stop,) = desk.broker.orders_of("stop", "BUY")
    assert (pos.side, pos.shares, stop["quantity"]) == (-1, 40, 40)
    assert stop["stop_price"] == pos.stop_price == pytest.approx(98.0, abs=0.05)
    assert asyncio.run(desk.algo.restore_stops({SYM: -40}))[SYM]
    assert [o["quantity"] for o in desk.broker.orders_of("stop", "BUY")] == [
        40,
        40,
    ]  # none was listed


def test_a_position_past_vwap_at_a_restart_is_still_protected(desk):
    desk.path = lambda i: 100.0 - i * 0.1  # VWAP 98, a long at 96
    desk.now = FAKE_NOW.replace(hour=10, minute=10, second=5)
    desk.algo.backend.ledger.add(SYM, 40)
    desk.broker.positions[SYM] = {
        "symbol": SYM,
        "position": 40,
        "avgCost": 97.1,
        "marketPrice": 96.0,
    }
    asyncio.run(desk.algo._reconcile())
    (stop,) = desk.broker.orders_of("stop", "SELL")
    assert stop["stop_price"] == round(96.0 * 0.995, 2)


def test_yesterdays_loss_doesnt_count_today(desk):
    desk.algo._day, desk.algo.daily_pnl = date(2026, 1, 2), -500.0
    desk.at(10, 15, 100.0)
    assert desk.algo.daily_pnl == 0.0


def test_a_short_stopped_out_is_booked_at_its_buy_fills(desk):
    desk.path = lambda i: 100.0 - i * 0.1
    pos = desk.at(10, 0, 97.1)
    pos.entry_time -= timedelta(minutes=5)
    desk.broker.positions.clear()
    fill = {
        "symbol": SYM,
        "side": "BOT",
        "shares": pos.shares,
        "price": 98.6,
        "orderRef": "algo:vwap_reversion",
    }
    desk.broker.executions = [fill | {"time": desk.now.isoformat()}]
    assert desk.at(10, 1, 98.0) is None
    assert "exited @ 98.60 (fills)" in desk.lines[-1] and "(stop)" in desk.lines[-1]
    assert desk.algo.daily_pnl == pytest.approx((pos.entry_price - 98.6) * pos.shares)


def test_a_position_being_closed_isnt_managed_any_more(desk, long):
    desk.broker.cancel_ends[long.hard_stop_id] = ("PendingCancel", 0)
    long.closing = "vwap"
    desk.at(10, 30, 105.9)
    assert len(desk.broker.cancelled) == 1, (
        "the exit was tried again; its stop isn't moved on top of that"
    )


def test_a_short_taken_over_keeps_its_working_stop(desk):
    desk.path = lambda i: 100.0 - i * 0.1
    desk.now = FAKE_NOW.replace(hour=10, minute=10, second=5)
    desk.algo.backend.ledger.add(SYM, -40)
    desk.broker.positions[SYM] = {
        "symbol": SYM,
        "position": -40,
        "avgCost": 97.1,
        "marketPrice": 96.0,
    }
    row = {
        "orderId": 77,
        "symbol": SYM,
        "action": "BUY",
        "orderType": "STP",
        "auxPrice": 98.2,
        "quantity": 40,
    }
    row |= {
        "orderRef": "algo:vwap_reversion",
        "status": "PreSubmitted",
        "filled": 0,
        "remaining": 40,
    }
    desk.broker.open_orders = [row]
    asyncio.run(desk.algo._reconcile())
    pos = desk.algo.active[SYM]
    assert (pos.hard_stop_id, pos.stop_price) == (77, 98.2) and not desk.broker.orders


def test_a_fill_the_account_doesnt_show_yet_isnt_taken_for_a_stop(desk):
    """IB's position list can miss a fill for a moment: dropped, the shares would have had no manager."""
    desk.path = lambda i: 100.0 + i * 0.1
    pos = desk.at(10, 0, 102.9)
    shown = desk.broker.positions.pop(SYM)
    assert desk.at(10, 0, 102.9, second=15) is pos
    desk.broker.positions[SYM] = shown
    assert desk.at(10, 1, 103.0) is pos and pos.hard_stop_id not in desk.broker.cancelled


def test_a_flatten_that_couldnt_close_restores_only_stops_of_what_it_knows(desk):
    desk.path = lambda i: 100.0 + i * 0.1
    pos = desk.at(10, 0, 102.9)
    pos.hard_stop_id = None
    got = asyncio.run(desk.algo.restore_stops({SYM: pos.shares, "DIA": 5}))
    assert got["DIA"] is None and got[SYM].startswith("stop ")
    stop = desk.broker.orders_of("stop")[-1]
    assert (stop["symbol"], stop["quantity"], stop["stop_price"]) == (
        SYM,
        pos.shares,
        pos.stop_price,
    )
