"""Once-a-day limits survive a restart: ORB's one attempt per symbol per day and gap
continuation's one entry pass per day are saved in ``logs/<key>.day.json``
(``utils.day_state``), with the day's own fills as the backstop when that file is missing or
unreadable. Before, both lived in memory only, and a restart's first cycle also cleared what
restart adoption had just set, so either algo could trade the same day twice."""

import asyncio
import json
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gap_continuation_algo as gap
import opening_range_breakout_algo as orb
from test_gap_continuation import NOW, daily, make_algo, quote

from conftest import bars_for
from utils import fills
from utils.day_state import DayState

NY = ZoneInfo("America/New_York")
ORB_NOW = datetime(2026, 7, 2, 10, 0, 0, tzinfo=NY)  # Thursday 10:00 ET
DAY = date(2026, 7, 2)


# --- DayState ---


def test_day_state_keeps_one_day_and_reads_anything_else_as_nothing(tmp_path):
    state = DayState("algo", log_dir=str(tmp_path))
    assert state.load(DAY) == {}  # no file yet
    assert state.save(DAY, traded=["TSLA"], entered=True)
    assert state.load(DAY) == {"traded": ["TSLA"], "entered": True}
    assert state.load(DAY + timedelta(days=1)) == {}  # a new day starts clean
    assert DayState("algo", log_dir=str(tmp_path)).load(DAY)["traded"] == ["TSLA"]  # a restart
    assert not os.path.exists(state.path + ".tmp")  # written atomically


def test_day_state_survives_a_corrupt_or_odd_file(tmp_path):
    state = DayState("algo", log_dir=str(tmp_path))
    for text in ("{not json", "", "[1, 2]", json.dumps({"traded": ["X"]})):  # last: no day
        with open(state.path, "w") as f:
            f.write(text)
        assert state.load(DAY) == {}
    assert state.save(DAY, entered=True)  # and is replaced by the next save
    assert state.load(DAY) == {"entered": True}


def test_day_state_save_reports_a_failed_write(tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    assert DayState("algo", log_dir=str(blocker)).save(DAY, entered=True) is False


def test_fills_traded_today_counts_the_algos_own_fills_of_the_day():
    now = datetime(2026, 7, 2, 11, 0, tzinfo=NY)

    def row(symbol, side, hour, ref="algo:orb", day=2):
        t = datetime(2026, 7, day, hour, 5, tzinfo=NY)
        return {"symbol": symbol, "side": side, "time": t.isoformat(), "orderRef": ref}

    execs = [
        row("TSLA", "BOT", 9),
        row("NVDA", "SLD", 10),
        row("AMD", "BOT", 10, ref="algo:gap_continuation"),  # another algo's
        row("META", "BOT", 10, ref=""),  # by hand
        row("QQQ", "BOT", 15, day=1),  # yesterday
    ]
    assert fills.traded_today(execs, "algo:orb", now) == {"TSLA", "NVDA"}
    assert fills.traded_today(execs, "algo:orb", now, side="BOT") == {"TSLA"}
    since = datetime(2026, 7, 2, 10, 0, tzinfo=NY)
    assert fills.traded_today(execs, "algo:orb", now, since=since) == {"NVDA"}
    utc = [{**execs[0], "time": "2026-07-02T13:05:00+00:00"}]  # 09:05 New York
    assert fills.traded_today(utc, "algo:orb", now) == {"TSLA"}


# --- ORB: one attempt per symbol per day ---


def orb_breakout(broker):
    """TSLA's 100-101 opening range, then a volume-confirmed breakout bar at 09:59."""
    specs = [(9, 30 + i, 100.5, 101.0, 100.0, 100.5, 1000) for i in range(15)]
    specs += [(9, 45 + i, 100.8, 101.0, 100.6, 100.9, 900) for i in range(14)]
    specs += [(9, 59, 101.0, 101.4, 101.0, 101.3, 2500)]
    broker.history["TSLA"] = bars_for("2026-07-02", specs)
    broker.quotes["TSLA"] = {
        "symbol": "TSLA", "bid": 101.28, "ask": 101.32, "last": 101.30, "spread_pct": 0.0004,
    }  # fmt: skip
    for s in orb.SYMBOLS:
        broker.history.setdefault(s, [])


def orb_algo(broker):
    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()
    return algo


def entries(broker, symbol):
    return [o for o in broker.orders if o.get("symbol") == symbol and o.get("action") == "BUY"]


def test_orb_restart_after_a_stop_out_gives_no_second_attempt(broker, monkeypatch):
    now = [ORB_NOW]
    monkeypatch.setattr(orb, "now_ny", lambda: now[0])
    orb_breakout(broker)

    async def run():
        first = orb_algo(broker)
        await first._reconcile()
        await first._cycle()
        assert "TSLA" in first.active and len(entries(broker, "TSLA")) == 1
        await first.backend.aclose()

        broker.positions.pop("TSLA")  # stopped out; the breakout bar still stands
        now[0] = ORB_NOW + timedelta(minutes=10)
        second = orb_algo(broker)  # the restart
        await second._reconcile()
        await second._cycle()
        assert "TSLA" in second.traded_today and "TSLA" not in second.active
        assert len(entries(broker, "TSLA")) == 1  # no second buy
        await second.backend.aclose()

        now[0] = ORB_NOW + timedelta(days=1)  # Friday: a new day, a new attempt
        third = orb_algo(broker)
        await third._reconcile()
        assert "TSLA" not in third.traded_today
        await third.backend.aclose()

    asyncio.run(run())


def test_orb_without_its_day_file_reads_todays_buys_from_the_fills(broker, monkeypatch):
    monkeypatch.setattr(orb, "now_ny", lambda: ORB_NOW)
    orb_breakout(broker)
    at = ORB_NOW.replace(hour=9, minute=50).isoformat()
    broker.executions = [
        {"symbol": "TSLA", "side": "BOT", "shares": 9, "time": at, "orderRef": "algo:orb"},
        {"symbol": "TSLA", "side": "SLD", "shares": 9, "time": at, "orderRef": "algo:orb"},
    ]
    algo = orb_algo(broker)
    os.makedirs(os.path.dirname(algo.day_state.path), exist_ok=True)
    with open(algo.day_state.path, "w") as f:
        f.write("{corrupt")

    async def run():
        await algo._reconcile()
        await algo._cycle()
        await algo.backend.aclose()

    asyncio.run(run())
    assert "TSLA" in algo.traded_today and not entries(broker, "TSLA")
    assert algo.day_state.load(DAY) == {"traded": ["TSLA"]}  # and saved again


def test_orb_restart_keeps_an_adopted_position_burned_through_the_first_cycle(broker, monkeypatch):
    """Adoption burns the symbol's attempt; the first cycle's day reset used to clear it."""
    monkeypatch.setattr(orb, "now_ny", lambda: ORB_NOW)
    orb_breakout(broker)
    broker.positions["TSLA"] = {
        "symbol": "TSLA", "position": 9, "avgCost": 101.0, "marketPrice": 101.3,
    }  # fmt: skip
    algo = orb_algo(broker)
    algo.backend.ledger.add("TSLA", 9)

    async def run():
        await algo._reconcile()
        await algo._cycle()
        await algo.backend.aclose()

    asyncio.run(run())
    assert "TSLA" in algo.traded_today
    assert algo.day_state.load(DAY) == {"traded": ["TSLA"]}


# --- gap continuation: one entry pass per day ---


def gappers(broker, symbols=("UP", "DOWN")):
    opens = {"UP": 104.0, "DOWN": 95.0, "MORE": 106.0}
    for symbol in symbols:
        broker.history[symbol] = daily(100.0, opens[symbol])
        broker.quotes[symbol] = quote(symbol, opens[symbol])


def gap_entries(broker):
    return [o for o in broker.orders if o.get("_kind") in ("limit", "bracket")]


def test_gap_restart_after_the_pass_runs_no_second_one(broker, monkeypatch):
    monkeypatch.setattr(gap, "TOP_N", 1)
    gappers(broker, ("UP", "MORE"))

    async def run():
        first = make_algo(broker, monkeypatch, ["UP", "MORE"])
        await first._reconcile()
        await first._cycle()
        assert first.entered_today and set(first.active) == {"MORE"}  # the bigger gap
        placed = len(gap_entries(broker))
        await first.backend.aclose()

        broker.positions.pop("MORE")  # its stop filled; UP still gaps
        second = make_algo(broker, monkeypatch, ["UP", "MORE"], now=NOW + timedelta(minutes=5))
        await second._reconcile()
        assert second.entered_today
        await second._cycle()
        assert not second.active and len(gap_entries(broker)) == placed
        await second.backend.aclose()

        nxt = make_algo(broker, monkeypatch, ["UP"], now=NOW + timedelta(days=1))
        await nxt._reconcile()
        assert not nxt.entered_today  # Friday's pass is still to run
        await nxt.backend.aclose()

    asyncio.run(run())


def test_gap_restart_holding_positions_runs_no_second_pass(broker, monkeypatch):
    """Adoption marks the pass as run; the first cycle's day reset used to clear that, and
    the second pass then opened new names beside the adopted ones."""
    gappers(broker)
    broker.positions["UP"] = {"symbol": "UP", "position": 14, "avgCost": 104.0, "marketPrice": 104}
    broker.open_orders = [
        {"orderId": 7, "symbol": "UP", "action": "SELL", "orderType": "STP", "auxPrice": 102.0}
    ]
    algo = make_algo(broker, monkeypatch, ["UP", "DOWN"], now=NOW + timedelta(minutes=5))
    algo.backend.ledger.add("UP", 14)  # no day file: a restart from before this fix

    async def run():
        await algo._reconcile()
        await algo._cycle()
        await algo.backend.aclose()

    asyncio.run(run())
    assert set(algo.active) == {"UP"} and "DOWN" not in broker.positions
    assert algo.day_state.load(DAY) == {"entered": True}


def test_gap_without_its_day_file_reads_the_pass_from_todays_fills(broker, monkeypatch):
    gappers(broker)
    own = {"symbol": "UP", "side": "BOT", "shares": 14, "orderRef": "algo:gap_continuation"}

    def restart(fill_at):
        broker.executions = [{**own, "time": fill_at.isoformat()}]
        algo = make_algo(broker, monkeypatch, ["UP", "DOWN"], now=NOW + timedelta(minutes=5))

        async def run():
            await algo._reconcile()
            await algo.backend.aclose()

        asyncio.run(run())
        if os.path.exists(algo.day_state.path):
            os.remove(algo.day_state.path)
        return algo.entered_today

    assert restart(NOW.replace(minute=0, second=30))  # an entry at 10:00:30: the pass ran
    assert not restart(NOW.replace(hour=2, minute=0))  # last night's close resent at 02:00
