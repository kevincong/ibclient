"""Order flow's rule since 2026-12-28 (``OFI_RULE=turn``): with a large day that turns against yesterday's direction.

Behind the made-up day: weeks of sessions that close at 100 with a high of 101 and a low of 99, so the mean daily range is 2%: large = past
101.20 or 98.80, a pause = 0.12% back in ten minutes, and yesterday may have gone up 0.6% at most (for a purchase)."""

import asyncio
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta

import pytest
import turn_day_algo as ofi
from backtest.bars import DataStore
from backtest.sim import runner
from backtest.sources import fetch

import utils.client as client
from app.core.market_calendar import rth_close
from utils import is_trading_day
from utils.market_hours import NY

NOON = datetime(2026, 7, 8, 12, 0, tzinfo=NY)  # a Wednesday
SYM, TODAY, REF = "SOXX", NOON.date(), "algo:order_flow_imbalance"


def sessions(n=20, today=TODAY, last=100.0):
    """Daily bars of the ``n`` sessions before ``today``; the last one closes at ``last``."""
    out, day = [], today
    while len(out) < n:
        day -= timedelta(days=1)
        if is_trading_day(day):
            out.append({"date": str(day), "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0})  # fmt: skip
    out[0]["close"] = last
    return out[::-1]


def minutes(upto, path):
    """Today's 1-minute bars before ``upto``; ``path(minute)`` = the close, None = no trade."""
    start = upto.replace(hour=9, minute=30, second=0, microsecond=0)
    n = int((upto - start).total_seconds() // 60)
    return [
        {"date": str(start + timedelta(minutes=i)), "open": p, "high": p, "low": p, "close": p, "volume": 9}
        for i in range(n) if (p := path(i)) is not None
    ]  # fmt: skip


def up(i):  # 102 until 10:19, then a pause: 101.70
    return 102.0 if i < 50 else 101.7


def down(i):
    return 98.0 if i < 50 else 98.3


class Desk:
    """The algo on the mock broker; ``at(h, m, price)`` runs one cycle then, the day's path in ``self.path``."""

    def __init__(self, broker, monkeypatch):
        self.broker, self.now, self.lines = broker, NOON, []
        self.path, self.days, self.asked = up, sessions(), []
        monkeypatch.setattr(ofi, "SYMBOLS", [SYM])
        monkeypatch.setattr(ofi, "now_ny", lambda: self.now)
        monkeypatch.setattr(ofi, "log", self.lines.append)
        monkeypatch.setattr(client, "CANCEL_CONFIRM_SECONDS", 0.02)
        monkeypatch.setattr(client, "CANCEL_POLL_SECONDS", 0.01)
        self.new()

    def new(self):
        self.algo = ofi.TurnDayAlgo()
        self.algo.backend.http = self.broker.client()

        async def history(symbol, size, duration, use_rth):
            assert symbol == SYM and use_rth
            self.asked.append(size)
            if size == "1 day":
                return self.days
            now = self.now.replace(second=0, microsecond=0) + timedelta(minutes=1)
            return minutes(now, self.path)  # the minute now running included, as IB sends it

        self.algo.backend.history = history

    def price(self, last, **more):
        quote = {"symbol": SYM, "bid": last - 0.01, "ask": last + 0.01, "last": last, "spread_pct": 0.0002}  # fmt: skip
        self.broker.quotes[SYM] = quote | more
        if SYM in self.broker.positions:
            self.broker.positions[SYM]["marketPrice"] = last

    def working(self):
        """/orders/open: its stops that still work, each for its own size."""
        gone = {i for i, s in self.broker.status.items() if s in ("Cancelled", "Inactive")}
        return [
            {**o, "orderType": "STP", "orderRef": REF, "status": "PreSubmitted", "remaining": o["quantity"]}
            for o in self.broker.orders_of("stop")
            if o["orderId"] not in gone and o["orderId"] not in self.broker.cancelled
        ]  # fmt: skip

    def at(self, hour, minute, last, second=5, **quote):
        self.broker.open_orders = self.working()
        self.now = self.now.replace(hour=hour, minute=minute, second=second, microsecond=0)
        self.price(last, **quote)
        self.algo.backend._data_checked_at = float("-inf")
        asyncio.run(self.algo._cycle())
        return self.algo.active.get(SYM)

    def fill(self, side, shares, price, at=None):
        """A fill of the algo's own order, as IB reports it."""
        row = {"symbol": SYM, "side": side, "shares": shares, "price": price, "orderRef": REF}
        self.broker.executions.append(row | {"time": (at or self.now).isoformat()})


@pytest.fixture
def desk(broker, monkeypatch):
    return Desk(broker, monkeypatch)


# ---- the rule


def test_what_is_known_before_the_open():
    rows = sessions(20, last=101.0)
    rows[-15] |= {"high": 500.0}  # the 15th session back doesn't count
    rows.append(
        {"date": str(TODAY), "open": 1, "high": 900, "low": 1, "close": 1}
    )  # nor does today
    got = ofi.days_before(rows, TODAY)
    assert (got.close, got.ret) == (101.0, pytest.approx(0.01))
    assert got.day_range == pytest.approx(0.02)


def test_the_range_counts_the_gap_from_the_close_before():
    rows = sessions(20)
    rows[-1] |= {"high": 107.0, "low": 105.0, "close": 106.0}  # 2 high, but 7 from the 100 before
    assert ofi.days_before(rows, TODAY).day_range == pytest.approx((13 * 0.02 + 0.07) / 14)


def test_too_few_sessions_or_a_missing_yesterday_is_unknown():
    assert ofi.days_before(sessions(15), TODAY) is not None
    assert ofi.days_before(sessions(14), TODAY) is None
    assert ofi.days_before(sessions(20)[:-1], TODAY) is None, "yesterday's session isn't there"
    assert ofi.days_before([], TODAY) is None
    monday = date(2026, 7, 6)  # after the 4th, observed on Friday
    rows = sessions(20, monday)
    assert rows[-1]["date"] == "2026-07-02" and ofi.days_before(rows, monday) is not None


@pytest.mark.parametrize(
    ("price", "earlier", "yesterday", "side"),
    [
        (101.7, 102.0, 0.0, 1), (98.3, 98.0, 0.0, -1),
        (101.1, 101.5, 0.0, 0), (98.9, 98.5, 0.0, 0),  # not far enough
        (101.7, 101.8, 0.0, 0), (101.7, 101.5, 0.0, 0), (98.3, 98.2, 0.0, 0),  # no pause
        (101.7, 102.0, 0.007, 0), (98.3, 98.0, -0.007, 0),  # yesterday went the same way
        (101.7, 102.0, 0.005, 1), (101.7, 102.0, -0.05, 1), (98.3, 98.0, 0.05, -1),
        (100.0, 101.0, 0.0, 0),
    ],
)  # fmt: skip
def test_the_side(price, earlier, yesterday, side):
    assert ofi.turn_side(price, earlier, ofi.Before(100.0, 0.02, yesterday)) == side


def test_a_look_uses_only_minutes_that_have_ended(desk):
    at = NOON.replace(hour=10, minute=30)
    desk.now = at.replace(second=5)
    rows = minutes(at + timedelta(minutes=1), lambda i: 100.0 + i)
    assert ofi.prices_at(rows, at) == (159.0, 149.0)  # the minutes 10:29 and 10:19
    assert ofi.prices_at(rows[:-2], at) is None, "10:29 isn't there yet"
    assert ofi.prices_at(rows[:5], at) is None and ofi.prices_at([], at) is None


def test_a_missing_bar_is_late_not_quiet(desk):
    """IB sends a bar for a minute without a trade as well."""
    at = NOON.replace(hour=10, minute=30)
    for gone in (49, 59):
        rows = minutes(at, lambda i, gone=gone: None if i == gone else 100.0 + i)
        assert ofi.prices_at(rows, at) is None


# ---- a day


def test_a_long_from_its_entry_to_the_close(desk):
    pos = desk.at(10, 30, 101.7)
    (entry,), (stop,) = desk.broker.orders_of("limit", "BUY"), desk.broker.orders_of("stop", "SELL")
    assert pos.side == 1 and pos.shares == entry["quantity"] == int(5000 // entry["limit_price"])
    assert (stop["stop_price"], stop["quantity"]) == (100.0, pos.shares)  # yesterday's close
    risk = (entry["limit_price"] - 100.0) * entry[
        "quantity"
    ]  # the stop is as far as the price has run
    assert any(f"(risk ${risk:,.0f} to the stop)" in line for line in desk.lines)
    for hour, minute in ((10, 35), (13, 0), (15, 54)):
        assert desk.at(hour, minute, 103.0) is pos
    assert len(desk.broker.orders) == 2, "nothing moves until the close"
    assert desk.at(15, 55, 103.0) is None
    (out,) = desk.broker.orders_of("limit", "SELL")
    assert out["quantity"] == pos.shares and 102.9 < out["limit_price"] < 103.0
    assert desk.broker.cancelled == [stop["orderId"]]
    assert "realized=+" in desk.lines[-1] and "(close)" in desk.lines[-1]


def test_a_short_is_its_mirror_image(desk):
    desk.path = down
    pos = desk.at(10, 30, 98.3)
    (stop,) = desk.broker.orders_of("stop", "BUY")
    assert pos.side == -1 and stop["stop_price"] == 100.0
    assert desk.algo.backend.ledger.shares(SYM) == -pos.shares
    assert desk.at(15, 55, 97.0) is None
    (out,) = desk.broker.orders_of("limit", "BUY")
    assert out["limit_price"] > 97.0 and "realized=+" in desk.lines[-1]
    assert desk.algo.backend.ledger.shares(SYM) == 0


@pytest.mark.parametrize(
    ("day", "hour", "minute", "second", "looks"),
    [
        (TODAY, 10, 25, 5, False), (TODAY, 10, 30, 2, False), (TODAY, 10, 30, 3, True), (TODAY, 10, 31, 30, True),
        (TODAY, 10, 31, 31, False), (TODAY, 10, 35, 5, True), (TODAY, 15, 0, 5, True), (TODAY, 15, 5, 5, False),
        (date(2026, 11, 27), 12, 0, 5, True), (date(2026, 11, 27), 12, 5, 5, False),  # closes at 13:00
    ],
)  # fmt: skip
def test_the_times_of_the_looks(desk, day, hour, minute, second, looks):
    desk.now = datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=NY)
    assert (desk.algo._due_look() is not None) is looks


def test_it_is_out_before_an_early_close(desk):
    desk.now = datetime(2026, 11, 27, 11, 0, tzinfo=NY)
    desk.days = sessions(20, desk.now.date())
    assert desk.at(11, 0, 101.7) is None  # the pause is over by then
    desk.path = lambda i: 102.0 if i < 85 else 101.7
    assert desk.at(11, 5, 101.7) is not None
    assert desk.at(12, 54, 102.0) is not None and desk.at(12, 55, 102.0) is None


def test_a_look_is_done_once_and_what_cant_be_read_is_asked_again(desk):
    days, desk.days = desk.days, []
    assert desk.at(10, 30, 101.7) is None and desk.asked == ["1 day"]
    desk.days, desk.path = days, lambda i: 100.0
    desk.at(10, 30, 101.7, second=20)
    asked = list(desk.asked)
    assert asked == ["1 day", "1 day", "1 min"]
    desk.at(10, 30, 101.7, second=40)
    assert desk.asked == asked, "done: not read again"
    desk.at(10, 35, 101.7)
    assert desk.asked == [*asked, "1 min"], "the days before are read once a day"


def test_one_trade_a_day_also_after_a_restart(desk):
    pos = desk.at(10, 30, 101.7)
    desk.fill("BOT", pos.shares, 101.7)
    desk.now += timedelta(minutes=2)
    desk.broker.positions.clear()  # stopped out
    desk.fill("SLD", pos.shares, 100.0)
    assert desk.at(10, 34, 101.7) is None and "realized=-" in desk.lines[-1]
    desk.path = lambda i: 102.0 if i % 90 < 80 else 101.7  # another pause
    before = len(desk.broker.orders)
    for restart in (False, True):
        if restart:
            desk.new()
        assert desk.at(10, 55, 101.7) is None and len(desk.broker.orders) == before


def test_yesterdays_trade_doesnt_count_and_unreadable_fills_wait(desk, monkeypatch):
    desk.fill("BOT", 49, 100.0, NOON - timedelta(days=1))
    real = desk.algo.backend.executions

    async def down():
        return None

    monkeypatch.setattr(desk.algo.backend, "executions", down)
    assert desk.at(10, 30, 101.7) is None and not desk.broker.orders
    monkeypatch.setattr(desk.algo.backend, "executions", real)
    assert desk.at(10, 30, 101.7, second=20) is not None


def test_an_unfilled_entry_may_be_tried_at_the_next_pause(desk):
    desk.broker.fill_all = False
    assert desk.at(10, 30, 101.7) is None and "did not fill" in desk.lines[-1]
    desk.broker.fill_all = True
    desk.path = lambda i: 102.0 if i < 55 else 101.7
    assert desk.at(10, 35, 101.7) is not None


@pytest.mark.parametrize(
    ("last", "quote", "why"),
    [
        (99.9, {}, "already back at yesterday's close"),
        (101.7, {"bid": None}, "no live bid/ask"),
        (101.7, {"spread_pct": 0.002}, "spread 0.20% > 0.10%"),
    ],
)
def test_it_says_why_it_stays_out(desk, last, quote, why):
    assert desk.at(10, 30, last, **quote) is None and not desk.broker.orders
    assert why in desk.lines[-1]


def test_no_entry_on_delayed_data_or_beside_somebodys_shares(desk):
    desk.broker.data_live = False
    assert desk.at(10, 30, 101.7) is None and "not live" in desk.lines[-1]
    desk.broker.data_live = True
    desk.path = lambda i: 102.0 if i < 55 else 101.7
    desk.broker.positions[SYM] = {"symbol": SYM, "position": 3, "avgCost": 100.0}
    assert desk.at(10, 35, 101.7) is None and not desk.broker.orders


def test_the_allocators_size_scales_the_trade(desk):
    desk.broker.sizes["order_flow_imbalance"] = 0.5
    assert desk.at(10, 30, 101.7).shares == 24  # of 49


def test_a_look_that_fails_doesnt_end_the_cycle(desk, monkeypatch):
    async def broken(symbol, at):
        raise RuntimeError("bad bars")

    monkeypatch.setattr(desk.algo, "_look", broken)
    assert desk.at(10, 30, 101.7) is None and "look error: bad bars" in desk.lines[-1]


# ---- the stop, and what can go wrong


@pytest.fixture
def long(desk):
    pos = desk.at(10, 30, 101.7)
    pos.entry_time -= timedelta(minutes=5)
    return pos


def test_a_stop_that_filled_is_booked_at_its_fills(desk, long):
    desk.fill("SLD", long.shares, 99.95)
    desk.broker.positions.clear()
    assert desk.at(11, 2, 99.9) is None
    loss = (99.95 - long.entry_price) * long.shares
    assert f"@ 99.95 (fills) realized={loss:+.2f} (stop)" in desk.lines[-1]


def test_a_fresh_fill_missing_from_the_positions_isnt_an_exit(desk):
    pos = desk.at(10, 30, 101.7)
    held = desk.broker.positions.pop(SYM)
    assert desk.at(10, 30, 101.7, second=12) is pos
    desk.broker.positions[SYM] = held
    assert desk.at(10, 30, 101.7, second=30) is pos


def test_unreadable_positions_change_nothing(desk, long):
    desk.broker.positions_fail = True
    assert desk.at(15, 56, 103.0) is long and not desk.broker.cancelled


def check(desk, times):
    for n in range(times):
        desk.at(11, 2, 101.7, second=10 * n)


@pytest.mark.parametrize("status", ["Cancelled", "Inactive", "never placed"])
def test_a_stop_that_no_longer_works_is_placed_again(desk, long, status):
    if status == "never placed":
        desk.broker.orders.remove(desk.broker.orders_of("stop")[0])
        long.stop_id = None
    else:
        desk.broker.status[long.stop_id] = status
    had = len(desk.broker.orders_of("stop"))
    check(desk, 1)
    assert len(desk.broker.orders_of("stop")) == had, "once can be an order on its way"
    check(desk, 4)
    stops = desk.broker.orders_of("stop", "SELL")
    assert len(stops) == had + 1 and long.stop_id == stops[-1]["orderId"]
    assert (stops[-1]["stop_price"], stops[-1]["quantity"]) == (100.0, long.shares)


def test_a_working_stop_is_left_alone(desk, long):
    check(desk, 5)
    assert len(desk.broker.orders_of("stop")) == 1 and not desk.broker.cancelled


def test_the_stop_follows_shares_sold_by_hand(desk, long):
    """49 held, 29 sold in TWS: a stop for 49 would open a short of 29."""
    old = long.stop_id
    desk.broker.positions[SYM]["position"] = 20
    check(desk, 2)
    assert desk.broker.cancelled == [old] and len(desk.broker.orders_of("stop")) == 1
    check(desk, 1)
    stop = desk.broker.orders_of("stop", "SELL")[-1]
    assert stop["quantity"] == long.shares == 20 and long.stop_id == stop["orderId"]


def test_a_stop_still_cancelling_is_waited_for(desk, long, monkeypatch):
    real = desk.working
    desk.broker.positions[SYM]["position"] = 20
    check(desk, 2)
    pending = [{**real()[0], "status": "PendingCancel"}] if real() else []
    pending = pending or [{"symbol": SYM, "action": "SELL", "orderRef": REF, "orderType": "STP",
                           "status": "PendingCancel", "orderId": long.stop_id, "remaining": 49}]  # fmt: skip
    monkeypatch.setattr(desk, "working", lambda: pending)
    check(desk, 3)
    assert len(desk.broker.orders_of("stop")) == 1 and len(desk.broker.cancelled) == 1


def test_a_position_turned_round_by_hand_ends_the_trade_and_its_stop(desk, long):
    desk.broker.positions[SYM]["position"] = -11  # 60 sold of 49
    check(desk, 5)
    assert not desk.algo.active and desk.broker.cancelled and not desk.working()
    assert not desk.broker.orders_of("limit", "SELL")


def test_a_stop_that_filled_beside_somebodys_shares_isnt_replaced(desk, long):
    """100 bought by hand since: the account still holds plenty, but the algo's own are sold."""
    old, shares = long.stop_id, long.shares
    desk.broker.positions[SYM]["position"] = 100
    desk.broker.status[old] = "Filled"
    desk.broker.orders_of("stop")[0]["_filled"] = shares
    monitored = [o for o in desk.working() if o["orderId"] != old]
    desk.working = lambda: monitored
    desk.fill("SLD", shares, 100.0)
    check(desk, 5)
    assert not desk.algo.active and desk.algo.backend.ledger.shares(SYM) == 0
    assert len(desk.broker.orders_of("stop")) == 1 and not desk.broker.orders_of("limit", "SELL")


def test_unreadable_open_orders_change_nothing(desk, long):
    desk.broker.status[long.stop_id] = "Cancelled"
    desk.broker.open_orders_fail = 5
    check(desk, 5)
    assert len(desk.broker.orders_of("stop")) == 1


def test_an_exit_after_shares_were_sold_and_its_stop_forgotten(desk, long):
    """The backend restarted since: it no longer knows the stop, and the account holds fewer shares."""
    desk.broker.orders.clear()
    desk.broker.positions[SYM]["position"] = 20
    desk.at(15, 55, 103.0)
    assert not desk.algo.active
    assert [o["quantity"] for o in desk.broker.orders_of("limit", "SELL")] == [20]


def test_each_exit_that_doesnt_fill_crosses_further(desk, long):
    desk.broker.fill_all = False
    long.unfilled = 0
    for second in range(0, 60, 10):
        desk.at(15, 55, 100.01, second=second)
    limits = [round(100.0 - o["limit_price"], 2) for o in desk.broker.orders_of("limit", "SELL")]
    assert limits[:4] == [0.02, 0.08, 0.32, 1.0] and set(limits[3:]) == {1.0}
    long.unfilled = 5000  # hours of a halt
    assert desk.at(15, 56, 100.01) is long and desk.working()


def test_a_stop_that_doesnt_fire_is_backed_up(desk, long, monkeypatch):
    async def failed(symbol, side, stop, price):
        return (symbol, side, stop, price) == (SYM, 1, 100.0, 99.0)

    monkeypatch.setattr(desk.algo.backend, "stop_failed", failed)
    assert desk.at(11, 2, 101.0) is long
    assert desk.at(11, 2, 99.0) is None and "(stop-failed)" in desk.lines[-1]


def test_an_exit_that_doesnt_fill_puts_the_stop_back_and_tries_again(desk, long):
    shares = long.shares
    desk.broker.fill_qty = 9
    assert desk.at(15, 55, 103.0) is long and long.shares == shares - 9
    stop = desk.broker.orders_of("stop", "SELL")[-1]
    assert stop["quantity"] == shares - 9 and long.stop_id == stop["orderId"]
    desk.broker.fill_qty = None
    assert desk.at(15, 55, 103.0, second=15) is None
    assert desk.broker.orders_of("limit", "SELL")[-1]["quantity"] == shares - 9


@pytest.mark.parametrize("filled", ["all", "some"])
def test_a_stop_that_fills_while_it_is_cancelled_is_never_sold_twice(desk, long, filled):
    shares, stop = long.shares, long.stop_id
    n = shares if filled == "all" else 10
    desk.broker.cancel_ends[stop] = ("Filled" if filled == "all" else "Cancelled", n)
    desk.at(15, 55, 103.0)
    assert not desk.broker.orders_of("limit", "SELL")
    if filled == "all":
        assert long.stopped and len(desk.broker.orders_of("stop")) == 1
        desk.fill("SLD", shares, 100.0)
        assert desk.at(15, 55, 103.0, second=20) is None and "(stop)" in desk.lines[-1]
    else:
        assert long.shares == shares - 10
        assert desk.broker.orders_of("stop", "SELL")[-1]["quantity"] == shares - 10


def test_an_unconfirmed_cancel_sends_nothing(desk, long, monkeypatch):
    async def unknown(*_):
        return "unknown"

    monkeypatch.setattr(desk.algo.backend, "cancel_confirmed", unknown)
    assert desk.at(15, 55, 103.0) is long and long.stop_id
    assert not desk.broker.orders_of("limit", "SELL")


# ---- restart and flatten


def restart(desk, position, price=101.0, orders=()):
    desk.broker.positions[SYM] = {"symbol": SYM, "position": position, "avgCost": 101.5, "marketPrice": price}  # fmt: skip
    desk.broker.open_orders = list(orders)
    desk.new()
    desk.algo.backend.ledger.add(SYM, position)
    asyncio.run(desk.algo._reconcile())
    return desk.algo.active.get(SYM)


def test_a_restart_keeps_its_working_stop(desk):
    own = {"orderId": 7, "symbol": SYM, "action": "SELL", "orderType": "STP", "auxPrice": 100.0, "quantity": 49,
           "orderRef": REF, "status": "Submitted"}  # fmt: skip
    desk.fill("BOT", 49, 101.5, NOON - timedelta(hours=1))
    pos = restart(desk, 49, orders=[own])
    assert pos.closing == "" and (pos.side, pos.shares, pos.stop_id, pos.stop_price) == (
        1,
        49,
        7,
        100.0,
    )
    assert not desk.broker.orders


@pytest.mark.parametrize(
    ("position", "price", "level"), [(49, 101.0, 100.0), (49, 99.0, 97.02), (-49, 98.0, 100.0)]
)
def test_a_restart_without_a_stop_places_one(desk, position, price, level):
    """At yesterday's close, or 2% away when the price is already past it."""
    pos = restart(desk, position, price)
    (stop,) = desk.broker.orders_of("stop", "SELL" if position > 0 else "BUY")
    assert stop["stop_price"] == pos.stop_price == level and stop["quantity"] == 49


@pytest.mark.parametrize("readable", [True, False])
def test_what_is_left_of_an_earlier_day_is_closed_at_once(desk, readable, monkeypatch):
    desk.fill("BOT", 49, 101.5, NOON - timedelta(days=1))
    if not readable:
        monkeypatch.setattr(
            desk.broker, "executions", None
        )  # no answer: not taken for "none today"
    pos = restart(desk, 49)
    assert pos.closing == ("leftover" if readable else "")
    if readable:
        assert desk.at(12, 1, 101.0) is None and "(leftover)" in desk.lines[-1]


def test_one_adopted_in_the_evening_is_closed_the_next_morning(desk):
    desk.now = NOON.replace(hour=17)
    desk.fill("BOT", 49, 101.5, NOON)
    pos = restart(desk, 49)
    assert pos.closing == ""
    desk.now += timedelta(days=1)
    assert desk.at(9, 30, 101.0) is None and "(leftover)" in desk.lines[-1]


def test_a_restart_replaces_a_stop_larger_than_what_is_left(desk):
    """Stopped, 29 of 49 sold by hand, started again: the old stop would sell 49."""
    own = {"orderId": 7, "symbol": SYM, "action": "SELL", "orderType": "STP", "auxPrice": 100.0, "quantity": 49,
           "remaining": 49, "orderRef": REF, "status": "PreSubmitted"}  # fmt: skip
    desk.fill("BOT", 49, 101.5, NOON - timedelta(hours=1))
    pos = restart(desk, 20, orders=[own])
    desk.working = lambda: [] if 7 in desk.broker.cancelled else [own]
    check(desk, 3)
    assert set(desk.broker.cancelled) == {7}
    assert desk.broker.orders_of("stop", "SELL")[-1]["quantity"] == pos.shares == 20


def test_a_start_with_nothing_held_cancels_its_old_stop_only(desk):
    """Sold in TWS while the algo was off: the stop left behind would open a short."""
    row = {"symbol": SYM, "action": "SELL", "orderType": "STP", "status": "PreSubmitted"}
    desk.broker.open_orders = [
        row | {"orderId": 7, "orderRef": REF},
        row | {"orderId": 8, "orderRef": "manual:dashboard"},
        row | {"orderId": 9, "orderRef": REF, "symbol": "OTHER"},
    ]
    asyncio.run(desk.algo._reconcile())
    assert desk.broker.cancelled == [7] and not desk.algo.active


def test_flatten_closes_its_own_and_a_failed_one_is_protected(desk, long):
    desk.broker.fill_all = False
    asyncio.run(desk.algo.flatten_owned())
    assert SYM in desk.algo.active
    got = asyncio.run(desk.algo.restore_stops({SYM: long.shares, "OTHER": 5}))
    assert got[SYM] and got["OTHER"] is None
    desk.broker.fill_all = True
    asyncio.run(desk.algo.flatten_owned())
    assert not desk.algo.active and not desk.broker.positions


@pytest.mark.parametrize("left", [0, 20])
def test_shares_closed_elsewhere_arent_sold_again(desk, long, left):
    desk.broker.positions[SYM]["position"] = left
    if not left:
        desk.broker.positions.clear()
    asyncio.run(desk.algo.flatten_owned())
    assert [o["quantity"] for o in desk.broker.orders_of("limit", "SELL")] == [left] * bool(left)
    assert not desk.algo.active and any("closed elsewhere" in x for x in desk.lines)


def test_a_flatten_with_unreadable_positions_sends_nothing(desk, long):
    desk.broker.positions_fail = True
    asyncio.run(desk.algo.flatten_owned())
    assert desk.algo.active and not desk.broker.cancelled


# ---- which rule runs


@pytest.mark.parametrize(
    ("rule", "out"),
    [(None, "TurnDayAlgo ['SOXX']"), ("book", "OrderFlowImbalanceAlgo ['SPY']"), ("x", None)],
)
def test_the_switch(rule, out):
    env = {k: v for k, v in os.environ.items() if not k.startswith("OFI_")}
    env |= {"OFI_RULE": rule} if rule else {}
    code = "import turn_day_algo as m; print(type(m.make_algo()).__name__, m.SYMBOLS)"
    folder = os.path.dirname(ofi.__file__)
    r = subprocess.run([sys.executable, "-c", code], cwd=folder, env=env, capture_output=True, text=True, check=False)  # fmt: skip
    assert r.stdout.strip() == out if out else "turn or book" in r.stderr


# ---- whole simulated days (made-up prices)


@pytest.fixture(scope="module", params=[3, 8])
def market(request, tmp_path_factory):
    store = DataStore(str(tmp_path_factory.mktemp("turn") / "gen"))
    fetch.generate(store, [SYM], 24, date(2026, 11, 30), seed=request.param, say=lambda _: None)
    return store


SMALL = {"RANGE_DAYS": 3, "FAR": 0.3, "YESTERDAY": 0.5}  # made-up days turn less often


def replay(store, day, **sim):
    (label, start, end) = runner.windows(store, day, day, (time(9, 25), time(16, 5)), False)[0]
    task = {"algo": "order_flow_imbalance", "data_dir": store.root, "label": label, "start": start, "end": end}  # fmt: skip
    r = runner.run_window(task | {"overrides": SMALL | {"SYMBOLS": [SYM]} | sim})
    assert r["error"] is None, r["error"]
    assert r["open"] == [] and r["working"] == [], "flat, and no order left"
    return r


def by_the_rule(store, day):
    """(side, minute of the first signal) read straight from the bars, not through the algo."""
    d = {str(datetime.fromtimestamp(b.ts, NY).date()): b for b in store.bars(SYM, "1day")}
    m = {}
    for b in store.bars(SYM):
        t = datetime.fromtimestamp(b.ts, NY)
        m.setdefault(str(t.date()), {})[t.hour * 60 + t.minute] = b.close
    known = [d[k] for k in sorted(d) if k < str(day)][-4:]
    a, b, c, e = known
    size = sum((max(y.high, x.close) - min(y.low, x.close)) / x.close for x, y in ((a, b), (b, c), (c, e))) / 3  # fmt: skip
    today, close = m[str(day)], rth_close(day)
    last = 15 * 60 - (16 * 60 - close.hour * 60 - close.minute)
    for at in range(630, last + 1, 5):
        now, then = today[at - 1], today[at - 11]
        side = 1 if now > e.close else -1
        if (
            side * (now / e.close - 1) > 0.3 * size
            and side * (e.close / c.close - 1) < 0.5 * size
            and side * (now / then - 1) < -0.06 * size
        ):
            return side, at
    return None


def test_it_trades_what_the_rule_says(market):
    seen = 0
    for day in market.days()[5:]:
        want, r = by_the_rule(market, day), replay(market, day)
        got = [(1 if t["side"] == "long" else -1, datetime.fromisoformat(t["entry_time"]).astimezone(NY)) for t in r["trades"]]  # fmt: skip
        assert len(got) == (want is not None), (day, want, got)
        if want:
            seen += 1
            assert got[0][0] == want[0] and 0 <= got[0][1].hour * 60 + got[0][1].minute - want[1] <= 1  # fmt: skip
            assert datetime.fromisoformat(r["trades"][0]["exit_time"]).astimezone(NY).time() <= rth_close(day)  # fmt: skip
    assert seen >= 3, "hardly a signal: these days test nothing"


def test_restarts_and_failing_requests_leave_nothing_behind(market):
    trades = 0
    for n, day in enumerate(market.days()[5:]):
        r = replay(market, day, **{"sim.fail": 0.05, "sim.restarts": 3, "sim.seed": n})
        trades += len(r["trades"])
        assert len({t["entry_time"] for t in r["trades"]}) <= 1, "one trade a day"
        assert all(t["shares"] * t["entry_price"] <= 5005 for t in r["trades"])
        assert not r["trades"] or by_the_rule(market, day)
    assert trades >= 3
