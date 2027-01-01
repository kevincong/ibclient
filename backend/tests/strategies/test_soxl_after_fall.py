"""SOXL after a falling day (``SOXL_RULE=after_fall``): bought at 10:00 when QQQ closed more than 0.6% lower
yesterday and SOXL is above its 9:30 open, sold at the next open unless QQQ fell again; stop 8%."""

import asyncio
from datetime import date, datetime, time, timedelta

import pytest
import soxl_after_fall_algo as sx
from backtest.bars import DataStore, ny_date
from backtest.sim import runner
from backtest.sources import fetch

from app.core.market_calendar import NY

TUE = datetime(2026, 12, 8, 10, 0, 20, tzinfo=NY)  # the session before is Monday 12-07
OPEN, UP, DOWN = 30.0, 30.4, 29.8


def closes(**by_day):
    """QQQ's daily bars, ``d07=600.0`` = its close on 12-07."""
    return [{"date": f"2026-12-{d[1:]}", "close": c} for d, c in by_day.items()]


FELL = {"d04": 600.0, "d07": 596.0}  # -0.67%
FELL_LITTLE = {"d04": 600.0, "d07": 596.5}  # -0.58%


def minutes(last, day="2026-12-08", first="09:30", until="09:59"):
    return [
        {"date": f"{day} {first}:00-05:00", "open": OPEN, "close": OPEN},
        {"date": f"{day} {until}:00-05:00", "open": last, "close": last},
        {"date": f"{day} 10:00:00-05:00", "open": 1.0, "close": 1.0},  # still forming: never read
    ]


def fill(side, at, symbol="SOXL"):
    return {"symbol": symbol, "side": side, "shares": 30.0, "price": 30.0, "orderRef": sx.ORDER_REF, "time": at.isoformat()}  # fmt: skip


@pytest.fixture
def algo(broker, monkeypatch):
    now = [TUE]
    monkeypatch.setattr(sx, "RULE", "after_fall")
    monkeypatch.setattr(sx, "STOP_LOSS_PCT", 0.08)
    monkeypatch.setattr(sx, "DISASTER_STOP_PCT", 0.0)
    monkeypatch.setattr(sx, "now_ny", lambda: now[0])
    a = sx.SoxlSoxsMomentumAlgo()
    a.backend.http = broker.client()
    a.now = now
    for s in ("SOXL", "SOXS"):
        broker.quotes[s] = {"symbol": s, "bid": 30.4, "ask": 30.42, "last": 30.41, "spread_pct": 0.0007}  # fmt: skip
    broker.history |= {"QQQ": closes(**FELL), "SOXL": minutes(UP)}
    return a


def cycles(algo, n=1, at=None):
    if at:
        algo.now[0] = at

    async def go():
        for _ in range(n):
            await algo._cycle()

    asyncio.run(go())


def hold(broker, algo, symbol="SOXL", cost=30.0):
    broker.positions[symbol] = {"symbol": symbol, "position": 30, "avgCost": cost}
    algo.backend.ledger.add(symbol, 30)


def sides(broker):
    return [(o["action"], o["symbol"]) for o in broker.orders_of("limit")]


def test_it_buys_once_after_a_fall_and_a_firm_first_half_hour(broker, algo):
    cycles(algo, 3)
    assert sides(broker) == [("BUY", "SOXL")]
    assert broker.orders_of("limit")[0]["quantity"] == int(1000 // 30.42)


@pytest.mark.parametrize(
    ("qqq", "soxl"),
    [
        (FELL_LITTLE, minutes(UP)),
        ({"d04": 600.0, "d07": 606.0}, minutes(UP)),
        (FELL, minutes(DOWN)),
        (FELL, minutes(OPEN)),
        ({"d04": 600.0}, minutes(UP)),  # yesterday's close isn't there
        ({"d03": 600.0, "d07": 590.0}, minutes(UP)),  # nor is the one before it
        ({**FELL_LITTLE, "d08": 500.0}, minutes(UP)),  # today's forming bar isn't yesterday
        (FELL, []),
        (FELL, minutes(UP, day="2026-12-07")),  # another day's bars
        (FELL, minutes(UP, first="09:31")),
        (FELL, minutes(UP, until="09:58")),
    ],
)
def test_it_buys_nothing_when(broker, algo, qqq, soxl):
    broker.history |= {"QQQ": closes(**qqq), "SOXL": soxl}
    cycles(algo, 3)
    assert sides(broker) == []


@pytest.mark.parametrize(
    ("clock", "bought"), [((9, 59, 50), 0), ((10, 0, 5), 1), ((10, 9, 50), 1), ((10, 10, 5), 0)]
)
def test_the_look_is_at_ten(broker, algo, clock, bought):
    h, m, s = clock
    cycles(algo, 2, TUE.replace(hour=h, minute=m, second=s))
    assert len(sides(broker)) == bought


def test_late_bars_are_asked_again_within_the_ten_minutes(broker, algo):
    broker.history["SOXL"] = []
    cycles(algo)
    broker.history["SOXL"] = minutes(UP)
    cycles(algo, 1, TUE + timedelta(minutes=2))
    assert sides(broker) == [("BUY", "SOXL")]


def test_an_entry_that_doesnt_fill_is_tried_again_until_ten_past(broker, algo):
    broker.fill_all = False
    cycles(algo, 2)
    assert sides(broker) == [("BUY", "SOXL")] * 2 and "SOXL" not in broker.positions
    broker.fill_all = True
    cycles(algo, 2, TUE.replace(minute=9))
    assert sides(broker) == [("BUY", "SOXL")] * 3  # filled: no fourth
    broker.positions.clear()
    cycles(algo, 2, TUE.replace(minute=9, second=50))
    assert len(sides(broker)) == 3  # a fill the positions don't show yet isn't bought twice


@pytest.mark.parametrize("why", ["wide", "delayed"])
def test_no_entry_into_a_wide_spread_or_on_delayed_prices(broker, algo, why):
    if why == "wide":
        broker.quotes["SOXL"] |= {"ask": 30.6, "spread_pct": 0.0065}
    else:
        broker.data_live = False
    cycles(algo, 2)
    assert sides(broker) == []


def test_the_resting_stop_follows_the_position(broker, algo, monkeypatch):
    """Placed 10% under the entry once bought, cancelled before the sale at the next open."""
    monkeypatch.setattr(sx, "DISASTER_STOP_PCT", 0.10)
    monkeypatch.setattr(sx, "CANCEL_CONFIRM_SECONDS", 1.0)
    cycles(algo)
    [stop], resting = broker.orders_of("stop"), algo._dstop["id"]
    entry = broker.positions["SOXL"]["avgCost"]
    assert stop["stop_price"] == round(entry * 0.90, 2) and stop["tif"] == "GTC"
    broker.history["QQQ"] = closes(**FELL, d08=600.0)
    cycles(algo, 1, NEXT)
    assert broker.cancelled == [resting]
    assert sides(broker)[-1] == ("SELL", "SOXL") and "SOXL" not in broker.positions


def test_not_a_second_time_on_a_day_it_was_stopped_out(broker, algo):
    """Also after a restart: the day's fills say it."""
    broker.executions = [fill("BOT", TUE), fill("SLD", TUE)]
    cycles(algo, 3, TUE + timedelta(minutes=5))
    assert sides(broker) == []


def test_unreadable_fills_wait(broker, algo, monkeypatch):
    async def none():
        return None

    monkeypatch.setattr(algo.backend, "executions", none)
    cycles(algo, 2)
    hold(broker, algo)
    cycles(algo, 2, TUE + timedelta(hours=2))
    assert sides(broker) == []


NEXT = datetime(2026, 12, 9, 9, 30, 10, tzinfo=NY)


@pytest.mark.parametrize(
    ("d08", "sold"), [(596.0, 1), (593.0, 1), (592.0, 0)], ids=["flat", "-0.5%", "-0.67%"]
)
def test_sold_at_the_next_open_unless_qqq_fell_again(broker, algo, d08, sold):
    hold(broker, algo)
    broker.history["QQQ"] = closes(**FELL, d08=d08)
    cycles(algo, 2, NEXT - timedelta(minutes=5))
    assert sides(broker) == []  # not before the open
    cycles(algo, 2, NEXT)
    assert sides(broker) == [("SELL", "SOXL")] * sold


def test_held_through_its_first_day(broker, algo):
    """A restart on the day it was bought reads that from the fills."""
    hold(broker, algo)
    broker.executions = [fill("BOT", TUE)]
    broker.history["QQQ"] = closes(d04=600.0, d07=601.0)
    cycles(algo, 2, TUE + timedelta(hours=5))
    assert sides(broker) == []


def test_a_soxs_position_of_the_old_rule_is_sold_even_after_a_fall(broker, algo):
    hold(broker, algo, "SOXS")
    broker.history["QQQ"] = closes(**FELL, d08=590.0)
    cycles(algo, 1, NEXT)
    assert sides(broker) == [("SELL", "SOXS")]


def test_unreadable_closes_delay_the_sale_a_quarter_of_an_hour(broker, algo):
    hold(broker, algo)
    broker.history["QQQ"] = []
    cycles(algo, 2, NEXT)
    assert sides(broker) == []
    cycles(algo, 1, NEXT.replace(minute=45))
    assert sides(broker) == [("SELL", "SOXL")]


@pytest.mark.parametrize(("bid", "sold"), [(27.8, 0), (27.4, 1)], ids=["-7%", "-9%"])
def test_the_stop_works_outside_regular_hours_too(broker, algo, bid, sold):
    hold(broker, algo)
    broker.executions = [fill("BOT", TUE)]
    broker.quotes["SOXL"] = {"symbol": "SOXL", "bid": bid, "ask": bid + 0.02, "last": bid, "spread_pct": 0.0007}  # fmt: skip
    cycles(algo, 1, TUE.replace(hour=17))
    assert sides(broker) == [("SELL", "SOXL")] * sold


def test_the_session_before_a_monday_is_friday(broker, algo):
    broker.history |= {"QQQ": closes(d03=600.0, d04=590.0), "SOXL": minutes(UP, day="2026-12-07")}
    cycles(algo, 1, TUE - timedelta(days=1))
    assert sides(broker) == [("BUY", "SOXL")]


def test_an_unknown_rule_is_refused():
    import os
    import subprocess
    import sys

    env = os.environ | {"SOXL_RULE": "both"}
    folder = os.path.dirname(sx.__file__)
    out = subprocess.run([sys.executable, "-c", "import soxl_after_fall_algo"], cwd=folder, env=env, capture_output=True, text=True, check=False)  # fmt: skip
    assert out.returncode and "after_fall or momentum" in out.stderr


# ---- whole simulated days (made-up prices), nights included


def replay(tmp_path_factory, seed, **sim):
    store = DataStore(str(tmp_path_factory.mktemp("after_fall") / "gen"))
    fetch.generate(store, ["QQQ", "SOXL", "SOXS"], 12, date(2026, 11, 24), seed=seed, say=lambda _: None)  # fmt: skip
    first, last = store.days()[0], store.days()[-1]
    (label, start, end) = runner.windows(store, first, last, (time(9, 25), time(16, 5)), True)[0]
    task = {"algo": "soxl_soxs", "data_dir": store.root, "label": label, "start": start, "end": end}
    r = runner.run_window(task | {"overrides": {"DISASTER_STOP_PCT": 0.10, **sim}})
    assert r["error"] is None, r["error"]
    return store, r


def by_the_rule(store):
    """[(day in, day out)] read straight from the bars, not through the algo; None = still held."""
    days = store.days()
    q = {str(ny_date(b.ts)): b.close for kind in ("1day", "1min") for b in store.bars("QQQ", kind)}
    known = sorted(q)
    fell = {
        c: q[b] / q[a] - 1 < -0.006 for a, b, c in zip(known, known[1:], known[2:], strict=False)
    }
    minute = {datetime.fromtimestamp(b.ts, NY).strftime("%Y-%m-%d %H:%M"): b for b in store.bars("SOXL")}  # fmt: skip
    out, busy = [], ""
    for n, d in enumerate(map(str, days)):
        firm = minute[f"{d} 09:59"].close > minute[f"{d} 09:30"].open
        if d < busy or not fell.get(d) or not firm:
            continue
        ends = [str(x) for x in days[n + 1 :] if not fell.get(str(x))]
        out.append((d, ends[0] if ends else None))
        busy = ends[0] if ends else "9"
    return out


@pytest.mark.parametrize("seed", [2, 5, 11])
def test_it_trades_what_the_rule_says_over_twelve_days(tmp_path_factory, seed):
    store, r = replay(tmp_path_factory, seed)
    want = by_the_rule(store)
    got = [(t["entry_time"], t["exit_time"]) for t in r["trades"]] + [(t["entry_time"], None) for t in r["open"]]  # fmt: skip

    def at(stamp):
        return stamp and datetime.fromisoformat(stamp).astimezone(NY)

    assert want, "no signal on these days: this seed tests nothing"
    assert [(str(at(a).date()), b and str(at(b).date())) for a, b in got] == want
    for a, b in got:
        assert time(10, 0) <= at(a).time() < time(10, 1)
        assert b is None or time(9, 30) <= at(b).time() < time(9, 31)


@pytest.mark.parametrize("seed", [2, 5, 11])
def test_restarts_and_failing_requests_leave_nothing_behind(tmp_path_factory, seed):
    store, r = replay(tmp_path_factory, seed, **{"sim.fail": 0.05, "sim.restarts": 6, "sim.seed": seed})  # fmt: skip
    assert r["starts"] == 7 and r["failed"] >= 10, "nothing went wrong: this tests nothing"
    rounds = r["trades"] + r["open"]
    days_in = [datetime.fromisoformat(t["entry_time"]).astimezone(NY).date() for t in rounds]
    assert {str(d) for d in days_in} <= {a for a, _ in by_the_rule(store)}
    assert all(t["side"] == "long" and t["shares"] * t["entry_price"] <= 1020 for t in rounds)
    for t in r["trades"]:  # never the day it was bought, unless stopped
        a, b = (datetime.fromisoformat(t[k]).astimezone(NY) for k in ("entry_time", "exit_time"))
        assert b.date() > a.date() or t["exit_price"] < 0.93 * t["entry_price"], t
    assert sum(n for _, n in r["working"]) <= sum(t["shares"] for t in r["open"])
