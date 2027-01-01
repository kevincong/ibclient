"""Did the agent's forecasts come true? (agents/score.py): what is noted when it makes one, when it is over,
how it is measured, and what the report says."""

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from backtest.bars import DataStore

from agents import score
from agents.journal import Journal
from app.core.market_calendar import NY, now_ny
from app.services.algos.algo_service import classify
from tests.agent_desk.test_agent_desk_algo import EARLY, TUESDAY, Run
from tests.agent_desk.test_agent_desk_algo import log as log
from tests.agent_desk.test_agents_core import reply, routine
from tests.agent_desk.test_agents_workflow import FRIDAY, MONDAY, day, market, opens, passes

SPY = (day(400), day(404, MONDAY), day(408, TUESDAY))


def journal(tmp_path):
    return Journal(tmp_path / "journal")


def run(tmp_path, *script, sorts=(), spy=SPY):
    """XYZ from 100 on Friday to 103 on Monday and 90 on Tuesday, SPY from 400 to 404 and 408."""
    sessions = [day(100), day(103, MONDAY), day(90, TUESDAY)]
    for symbol, days in (("XYZ", sessions), ("SPY", spy)):
        if days:
            daily = [
                {"date": str(start.date()), "volume": 1e6}
                | dict.fromkeys(("open", "high", "low", "close"), price)
                for start, _, price in days
            ]
            DataStore(str(tmp_path / "bars")).save(symbol, daily, "1day")
    if spy:
        market(tmp_path, list(spy), "SPY")
    return Run(tmp_path, sessions, *script, sorts=sorts)


# --- in the process ---


def test_a_forecast_is_measured_once_after_its_last_day(tmp_path, log):
    """Passed on Friday, "up over one day": on Monday the stock closed 3% higher and SPY 1%."""
    r = run(tmp_path, passes(chance=0.6, hold_days=1))
    r.until(MONDAY.replace(hour=16, minute=14))
    assert journal(tmp_path).all("scores.jsonl") == []
    r.until(MONDAY.replace(hour=17), start=MONDAY.replace(hour=16, minute=14))
    r.until(TUESDAY.replace(hour=17), start=MONDAY.replace(hour=17))
    (row,) = journal(tmp_path).all("scores.jsonl")
    assert (row["symbol"], row["said"], row["side"]) == ("XYZ", "pass_event", 1)
    assert row["last"] == "2026-11-16"
    assert row["stock"] == pytest.approx(0.03, abs=2e-4)
    assert row["market"] == pytest.approx(0.01, abs=2e-4)
    (said,) = [line for line in log if "forecasts that ended" in line]
    assert said == (
        "Mon 16:19:00 forecasts that ended: 1 more. Of 1 with a view so far, 100% came true (it said 60%), "
        "+1.99% next to the market"
    )
    assert classify(said[13:]) == "info"  # no alert


def test_a_trade_is_a_forecast_too_and_the_first_look_is_followed(tmp_path):
    r = run(tmp_path, opens(direction="down", hold_days=1))
    r.until(MONDAY.replace(hour=17))
    look, trade = journal(tmp_path).all("forecasts.jsonl")
    assert (look["kind"], look["said"], look["days"]) == ("sort", "worth_reading", 5)
    assert (trade["kind"], trade["said"], trade["side"]) == ("study", "open_position", -1)
    for row in (look, trade):  # the prices it was shown
        assert row["price"] == pytest.approx(100, abs=0.1)
        assert row["market_price"] == pytest.approx(400, abs=0.4)
        assert row["day_range"] == pytest.approx(0.02, abs=1e-3)
    (row,) = journal(tmp_path).all("scores.jsonl")
    assert row["run"] == trade["run"]


def test_no_decision_is_no_forecast(tmp_path):
    r = run(tmp_path, reply("Hm."), reply("Hm."), sorts=[routine()])
    r.inbox.put(replace(EARLY, id="n2"))
    r.until(FRIDAY + timedelta(minutes=10))
    said = journal(tmp_path).all("forecasts.jsonl")
    assert [(x["kind"], x["said"]) for x in said] == [
        ("sort", "routine"),
        ("sort", "worth_reading"),
    ]


def test_without_prices_it_says_so_and_asks_again(tmp_path, log):
    """A backend that doesn't answer must not use up the evening's look."""
    r = run(tmp_path, passes(hold_days=1), spy=())
    asked = []

    async def count(algo):
        real = algo.backend.history

        async def history(symbol, *args, **kwargs):
            asked.append(symbol)
            return await real(symbol, *args, **kwargs)

        algo.backend.history = history

    r.until(MONDAY.replace(hour=17), meanwhile=count)
    assert journal(tmp_path).all("scores.jsonl") == []
    assert [x for x in log if "score error" in x] == [
        "Mon 16:15:00 score error: RuntimeError: the backend has no daily price of SPY for 2026-11-16"
    ]
    assert asked[-3:] == ["SPY"] * 3  # 16:15, 16:30, 16:45


def test_it_looks_once_after_each_close_and_never_during_the_session(tmp_path, monkeypatch):
    """The first time also for the days before, in case it was stopped then."""
    looks = []

    async def catch_up(records, backend, over):
        looks.append(f"{now_ny():%a %H:%M} {over:%a}")
        return []

    monkeypatch.setattr(score, "catch_up", catch_up)
    run(tmp_path, passes()).until(TUESDAY.replace(hour=18))
    assert looks == ["Fri 16:00 Thu", "Fri 16:15 Fri", "Mon 16:15 Mon", "Tue 16:15 Tue"]


@pytest.mark.parametrize(
    "now, over",
    [
        (datetime(2026, 12, 23, 16, 14), "2026-12-22"),
        (datetime(2026, 12, 23, 16, 15), "2026-12-23"),
        (datetime(2026, 12, 24, 9, 0), "2026-12-23"),
        (datetime(2026, 12, 24, 13, 14), "2026-12-23"),
        (datetime(2026, 12, 24, 13, 15), "2026-12-24"),  # closed at 13:00
        (datetime(2026, 12, 25, 18, 0), "2026-12-24"),
        (datetime(2026, 12, 28, 8, 0), "2026-12-24"),
    ],
)
def test_the_last_day_that_is_over(now, over):
    assert score.last_day_over(now.replace(tzinfo=NY)).isoformat() == over


# --- how it is measured ---

THURSDAY = datetime(2026, 12, 3, 10, 0, tzinfo=NY)


def said(run="r1", kind="study", when=THURSDAY, **changes):
    row = {
        "time": when.timestamp(), "run": run, "kind": kind, "event": "n", "symbol": "MFIC",
        "said": "pass_event", "days": 3, "side": 1, "chance": 0.55,
        "price": 10.0, "day_range": 0.02, "market_price": 600.0,
    }  # fmt: skip
    return row | changes


class Bars:
    """Daily bars: {symbol: {day: (close, close with dividends)}}. Each day's bar goes 1% either way."""

    def __init__(self, closes):
        self.closes, self.asked = closes, []

    async def history(self, symbol, bar_size, duration, use_rth, adjusted=False):
        assert (bar_size, use_rth) == ("1 day", True)
        self.asked.append((symbol, adjusted))
        return [
            {
                "date": day,
                "close": c[adjusted],
                "low": c[adjusted] * 0.99,
                "high": c[adjusted] * 1.01,
            }
            for day, c in self.closes.get(symbol, {}).items()
        ]


REAL = {  # MFIC, paid 0.31 a share on 2026-12-08: IB's own bars, read on 2026-12-24
    "MFIC": {
        "2026-12-03": (10.18, 9.868162),
        "2026-12-04": (10.21, 9.897243),
        "2026-12-07": (10.12, 9.81),
        "2026-12-08": (9.68, 9.68),
    },
    "SPY": {f"2026-12-0{n}": (600.0, 600.0) for n in (3, 4, 7, 8)},
}


def measure(tmp_path, *rows, closes=REAL, over="2026-12-08"):
    j, bars = journal(tmp_path), Bars(closes)
    for row in rows:
        j.forecast(row)
    added = asyncio.run(score.catch_up(j, bars, datetime.fromisoformat(over).date()))
    assert added == j.all("scores.jsonl")
    return added, bars


def test_a_dividend_is_not_a_loss(tmp_path):
    """The price fell 3.2% from 10.00 to 9.68, but 0.31 of it was paid out."""
    ((row,), _) = measure(tmp_path, said())
    assert (
        row["stock"]
        == pytest.approx(10.18 / 10 * 9.68 / 9.868162 - 1)
        == pytest.approx(-0.0014, abs=1e-4)
    )
    assert row["market"] == 0


@pytest.mark.parametrize(
    "changes, closes",
    [
        ({"price": 100.0}, REAL),  # 1 share became 10 since
        ({"market_price": None}, REAL),  # SPY had no quote then
        ({"symbol": "GONE"}, REAL),
        (
            {},
            REAL | {"MFIC": {"2026-12-03": (10.18, 9.87)}},
        ),  # bought by somebody: no bars any more
    ],
)
def test_what_cannot_be_measured_is_left_out_and_counted(tmp_path, changes, closes):
    ok = said("r2", symbol="SPY", price=600.0)
    (added, _) = measure(tmp_path, said(**changes), ok, closes=closes)
    assert [row["run"] for row in added] == ["r2"]
    over = datetime(2026, 12, 8).date()
    assert score.report(journal(tmp_path), over)[0] == (
        "Forecasts that ended: 1, with a view: 1. Still running: 0. No prices found: 1."
    )


def test_each_stock_is_asked_for_once(tmp_path):
    (added, bars) = measure(tmp_path, *[said(f"r{n}") for n in range(5)])
    assert len(added) == 5 and sorted(bars.asked) == [
        ("MFIC", False), ("MFIC", True), ("SPY", False), ("SPY", True),
    ]  # fmt: skip


def test_forecasts_of_earlier_days_are_found(tmp_path):
    """Each day has its own folder."""
    folder = tmp_path / "journal" / "2026-12-03"
    folder.mkdir(parents=True)
    (folder / "forecasts.jsonl").write_text(json.dumps(said("r0")) + "\n")
    (added, _) = measure(tmp_path, said("r1"))
    assert [row["run"] for row in added] == ["r0", "r1"]


def test_nothing_due_asks_for_nothing(tmp_path):
    (added, bars) = measure(tmp_path, said(), over="2026-12-07")
    assert added == [] and bars.asked == []


# --- what it says ---


def scored(n, day, side=1, chance=0.6, stock=0.02, market=0.0, **changes):
    when = datetime(2026, 11, 2, 10, 0, tzinfo=NY) + timedelta(days=day)
    row = said(f"r{n}", when=when, side=side, chance=chance, **changes)
    return row | {"last": "2026-12-01", "stock": stock, "market": market}


def told(tmp_path, rows, open_=()):
    j = journal(tmp_path)
    for row in rows:
        j.forecast(row)
        j.score(row)
    for row in open_:
        j.forecast(row)
    return score.report(j, datetime(2026, 12, 8).date())


def test_the_report(tmp_path):
    """Three forecasts with a view: two came true. Short of ten days, no t."""
    rows = [
        scored(1, 0, chance=0.55, stock=0.03, market=0.01),  # +2% its way
        scored(
            2, 0, side=-1, chance=0.6, stock=0.01, market=0.01 + 0.04
        ),  # down, and it fell behind: +4%
        scored(3, 1, chance=0.8, stock=-0.03, said="open_position"),  # -3%
        scored(4, 1, chance=0.5, stock=0.5),  # no view
        scored(5, 1, kind="sort", said="routine", stock=-0.02, market=0.0),  # one daily range
        scored(6, 1, kind="sort", said="worth_reading", stock=0.06),
        scored(7, 1, kind="sort", said="worth_reading", stock=0.02),
    ]
    waiting = said("r8", when=datetime(2026, 12, 8, 10, 0, tzinfo=NY))
    assert told(tmp_path, rows, [waiting, said("r9")]) == [
        "Forecasts that ended: 4, with a view: 3. Still running: 1. No prices found: 1.",
        "",
        "                          number   came true   it said   its way      t",
        "with a view                    3         67%       65%    +0.00%       ",
        "  it opened a position         1          0%       80%    -3.00%       ",
        "  up to 55% sure               1        100%       55%    +2.00%       ",
        "  up to 60%                    1        100%       60%    +4.00%       ",
        "  more than 60%                1          0%       80%    -3.00%       ",
        "",
        "Its way: how far the stock went next to SPY in the direction it said, before a trade's",
        "costs of about 0.2%. t: from 10 days on; under 2 it can be luck.",
        "",
        "First look, how far the stock was from the market 5 days later:",
        "  worth reading  2.0 daily ranges (2)",
        "  routine        1.0 daily ranges (1)",
    ]


def test_forty_forecasts_of_one_day_are_one_day(tmp_path):
    """Nine days a little wrong and one with forty right ones: counted one by one that looks like skill."""
    rows = [scored(n, n, stock=-0.01 - 0.001 * n) for n in range(9)]
    rows += [scored(100 + n, 9, stock=0.02) for n in range(40)]
    line = told(tmp_path, rows)[3]
    assert line.split() == ["with", "a", "view", "49", "82%", "60%", "-1.06%", "-3.0"]


def test_the_report_before_anything_is_over(tmp_path):
    assert told(tmp_path, []) == [
        "Forecasts that ended: 0, with a view: 0. Still running: 0. No prices found: 0."
    ]
    assert score.in_short([scored(1, 0, chance=0.5)]) == "None had a view so far"
