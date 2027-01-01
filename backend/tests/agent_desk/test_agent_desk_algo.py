"""The agent's own process (algo/agent_desk_algo.py): days on the simulated market with scripted answers
in place of the model's. What it does without being asked: stops, last days, one review a day, news in
order, and stopping when it should."""

import asyncio
import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import agent_desk_algo as module
import httpx
import pytest
from backtest.sim import vclock

from agents import config, trader
from agents.account import Book, NotNow
from agents.inbox import Inbox, fresh_since
from agents.journal import Journal
from agents.llm import Claude
from agents.loop import Refused
from agents.sec import Filing
from app.core.market_calendar import NY, now_ny
from tests.agent_desk.test_agents_core import Api, reply, routine
from tests.agent_desk.test_agents_workflow import (
    FRIDAY,
    MONDAY,
    NEWS,
    day,
    market,
    opens,
    passes,
    until,
)
from utils.runtime import flatten_until_flat

TUESDAY = MONDAY + timedelta(days=1)
KEEP = reply(("keep_position", {"reason": "Nothing changed."}))
EARLY = replace(NEWS, time=FRIDAY - timedelta(minutes=30))


class Run:
    """``Run(...).until(when)``: the process from Friday 9:30 on; ``meanwhile`` runs beside it."""

    def __init__(self, tmp_path, sessions, *script, news=(EARLY,), cap=5.0, source=None, sorts=()):
        self.path, self.backend, self.cap = tmp_path, market(tmp_path, sessions), cap
        self.source = source
        self.api, self.logs = Api(*script, simulated=True, sorts=list(sorts)), []
        self.inbox = Inbox(tmp_path / "inbox")
        for event in news:
            assert self.inbox.put(event)

    def algo(self):
        claude = Claude(Journal(self.path / "journal"), cap_usd=self.cap, client=self.api.client)
        algo = module.AgentDeskAlgo(claude, self.inbox, self.source)
        algo.backend.http = self.backend.client()
        return algo

    def until(self, when, start=FRIDAY, meanwhile=None, ending=None):
        async def main():
            algo = self.algo()
            running = asyncio.create_task(algo.run())
            beside = asyncio.create_task(meanwhile(algo)) if meanwhile else None
            await until(when)
            assert beside is None or beside.done()
            if ending:
                await ending(algo)
            stopped_by_itself = running.done()
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            return stopped_by_itself

        return vclock.run(main(), start.timestamp())

    @property
    def held(self):
        return {s: p.qty for s, p in self.backend.broker.positions.items() if p.qty}

    @property
    def stops(self):
        return [(o.quantity, o.stop) for o in self.backend.broker.live.values()]

    @property
    def waiting(self):
        return [event.id for event in self.inbox.waiting(FRIDAY)]

    def asked(self):
        j = Journal(self.path / "journal")
        rows = [r for r in j.read("runs.jsonl", j._today()) if r["kind"] != "sort"]
        return [(r["kind"], r["event"], r["reason"]) for r in rows]

    def looks(self):
        j = Journal(self.path / "journal")
        rows = j.read("events.jsonl", j._today())
        return [(r["symbol"], r.get("not_traded") or r.get("not_now") or r["moved"]) for r in rows]


@pytest.fixture(autouse=True)
def log(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    lines = []
    monkeypatch.setattr(module, "log", lambda line: lines.append(f"{now_ny():%a %H:%M:%S} {line}"))
    return lines


def test_a_trade_from_the_news_to_its_last_day(tmp_path, log):
    """Bought on Friday for two days: reviewed on Monday and Tuesday at 10:00, closed on Tuesday at
    15:50. Nobody told it to close."""
    r = Run(
        tmp_path, [day(100), day(101, MONDAY), day(102, TUESDAY)], opens(hold_days=2), KEEP, KEEP
    )
    r.until(TUESDAY.replace(hour=16, minute=30))
    assert r.asked() == [
        ("study", "n1", "open_position"),
        ("review", "n1", "keep_position"),
        ("review", "n1", "keep_position"),
    ]
    assert r.held == {} and r.stops == []
    (trip,) = r.backend.broker.trips
    entered, left = (datetime.fromtimestamp(t, NY) for t in (trip.entry_time, trip.exit_time))
    assert f"{entered:%a %H:%M}" == "Fri 09:35" and f"{left:%a %H:%M}" == "Tue 15:50"
    assert "Fri 09:35:00 [XYZ] study: opened, up 62% over 2 days. Outlook raised." in log
    (line,) = [x for x in log if "exited" in x]
    assert (
        line.startswith("Tue 15:50")
        and "(last day)" in line
        and f"realized={trip.pnl:+.2f}" in line
    )
    assert [x[:9] for x in log if " review: " in x] == ["Mon 10:00", "Tue 10:00"]


def test_a_half_day_ends_three_hours_earlier(tmp_path, log):
    """The day before Christmas closes at 13:00: its last day's close comes at 12:50, and news after 12:45
    waits until Monday."""
    before = datetime(2026, 12, 23, 9, 30, tzinfo=NY)
    half, monday = before + timedelta(days=1), before + timedelta(days=5)
    early = replace(NEWS, time=before - timedelta(minutes=30))
    sessions = [day(100, before), day(101, half, 210), day(102, monday)]
    r = Run(tmp_path, sessions, opens(hold_days=1), KEEP, passes(), news=(early,))

    async def late(algo):
        await until(half.replace(hour=12, minute=46))
        r.inbox.put(replace(NEWS, id="n2", time=now_ny()))

    r.until(monday + timedelta(minutes=10), start=before, meanwhile=late)
    assert [x[:9] for x in log if "exited" in x] == ["Thu 12:50"] and r.held == {}
    assert [x[:9] for x in log if " study: " in x] == ["Wed 09:35", "Mon 09:35"]


def test_routine_news_is_done_after_the_first_reader(tmp_path, log):
    more = replace(EARLY, id="n2", time=EARLY.time + timedelta(minutes=1))
    r = Run(tmp_path, [day(100)], passes(), news=(EARLY, more), sorts=[routine()])
    r.until(FRIDAY + timedelta(minutes=10))
    assert len(r.api.sorted) == 2 and len(r.asked()) == 1 and r.waiting == []
    assert "Fri 09:35:00 [XYZ] sort: routine. A buyback that is already running." in log


def test_news_waits_while_the_first_reader_is_down(tmp_path):
    r = Run(tmp_path, [day(100)], passes(), sorts=[529, 529])
    r.until(FRIDAY + timedelta(minutes=6))
    assert r.asked() == [] and r.waiting == ["n1"]
    r.until(FRIDAY + timedelta(minutes=12), start=FRIDAY + timedelta(minutes=6))
    assert [a[2] for a in r.asked()] == ["pass_event"] and r.waiting == []


def test_news_waits_for_the_market_and_is_studied_once(tmp_path):
    late = replace(EARLY, id="n2", time=EARLY.time + timedelta(minutes=5))
    r = Run(tmp_path, [day(100)], passes(), passes(), news=(late, EARLY))
    seen = []

    async def before_the_open(algo):
        await until(FRIDAY + timedelta(minutes=4))
        seen.append(len(r.api.requests))

    r.until(FRIDAY + timedelta(minutes=10), meanwhile=before_the_open)
    assert seen == [0] and [a[1] for a in r.asked()] == ["n1", "n2"]
    assert r.waiting == []
    assert not r.inbox.put(EARLY)  # dealt with: the same news isn't studied again


def test_news_on_a_stock_it_holds_becomes_a_review(tmp_path):
    close = reply(("close_position", {"reason": "The outlook was cut."}))
    r = Run(tmp_path, [day(100)], opens(), close)
    bad = replace(NEWS, id="n2", time=FRIDAY + timedelta(hours=1), title="XYZ cuts its outlook")

    async def later(algo):
        await until(bad.time)
        r.inbox.put(bad)

    r.until(FRIDAY + timedelta(hours=2), meanwhile=later)
    assert [a[::2] for a in r.asked()] == [("study", "open_position"), ("review", "close_position")]
    assert r.held == {} and "XYZ cuts its outlook" in r.api.requests[1]["messages"][0]["content"]


def test_news_after_the_close_waits_for_the_morning(tmp_path):
    """Also about a stock it holds: nothing could be done about it at night."""
    r = Run(tmp_path, [day(100), day(101, MONDAY)], opens(), KEEP)
    evening = replace(NEWS, id="n2", time=FRIDAY.replace(hour=17), title="XYZ names a new CFO")

    async def later(algo):
        await until(evening.time)
        r.inbox.put(evening)
        await until(FRIDAY.replace(hour=22))
        assert len(r.api.requests) == 1

    r.until(MONDAY + timedelta(minutes=10), meanwhile=later)
    assert [a[0] for a in r.asked()] == ["study", "review"]
    assert "XYZ names a new CFO" in r.api.requests[1]["messages"][0]["content"]
    assert "Monday 2026-11-16 09:35" in r.api.requests[1]["messages"][0]["content"]


def test_a_stop_that_filled_is_noticed_and_logged(tmp_path, log):
    r = Run(tmp_path, [day(100, count=30), day(95, FRIDAY + timedelta(minutes=30), 60)], opens())
    r.until(FRIDAY + timedelta(hours=1))
    assert r.held == {} and r.stops == []
    (line,) = [x for x in log if "exited" in x]
    assert "(stop filled or closed by hand)" in line and "realized=-" in line
    assert line < "Fri 10:00:20" and not any("hasn't fired" in x for x in log)


def test_a_stop_that_does_not_fire_is_backed_up(tmp_path, log):
    """IB held a stop for a share locate on 2026-12-22 and it never triggered."""
    r = Run(tmp_path, [day(100, count=30), day(95, FRIDAY + timedelta(minutes=30), 60)], opens())

    async def deaf(algo):
        await until(FRIDAY + timedelta(minutes=20))
        for order in r.backend.broker.live.values():
            order.outside_rth, order.symbol = False, "NOWHERE"  # still listed, no price reaches it

        row = {"symbol": "XYZ", "orderType": "STP", "orderId": 2, "quantity": 19, "filled": 0}

        async def listed():
            return [row | {"orderRef": algo.account.ref}]

        algo.backend.open_orders = listed

    r.until(FRIDAY + timedelta(minutes=40), meanwhile=deaf)
    assert r.held == {} and any("(its stop didn't fire)" in x for x in log)


def test_a_missing_stop_comes_back_within_a_minute(tmp_path, log):
    r = Run(tmp_path, [day(100)], opens())
    seen = []

    async def lose_it(algo):
        await until(FRIDAY + timedelta(minutes=20))
        seen.append(r.stops)
        await algo.backend.cancel(algo.account.book.positions["XYZ"].stop_id)
        seen.append(r.stops)

    r.until(FRIDAY + timedelta(minutes=21, seconds=16), meanwhile=lose_it)
    before, lost = seen
    assert lost == [] and r.stops == before and any("now one at 96" in x for x in log)


def test_a_close_that_leaves_no_stop_is_put_right_at_the_next_look(tmp_path):
    """The backend restarts in the middle of the last day's close: nothing sold, the stop gone."""
    r = Run(tmp_path, [day(100), day(101, MONDAY)], opens(hold_days=1))
    seen = []

    async def fails_once(algo):
        await until(MONDAY.replace(hour=15, minute=49))
        real = algo.backend.fill_limit

        async def lost(*args, **kwargs):
            algo.backend.fill_limit = real
            return None

        algo.backend.fill_limit = lost
        await until(MONDAY.replace(hour=15, minute=50, second=10))
        seen.append((r.held, r.stops))

    r.until(MONDAY.replace(hour=15, minute=51), meanwhile=fails_once)
    assert seen == [({"XYZ": 19}, [])] and r.held == {} and r.stops == []


def test_a_stop_lost_on_the_way_is_back_at_the_next_look(tmp_path):
    """The model closes, the answer gets lost: 15 s without a stop at most, not a minute."""
    close = reply(("close_position", {"reason": "The outlook was cut."}))
    r = Run(tmp_path, [day(100)], opens(), close, KEEP)
    bare = []

    async def loses(algo):
        async def lost(*args, **kwargs):
            return None

        await until(FRIDAY + timedelta(hours=1, seconds=2))
        algo.backend.fill_limit = lost
        r.inbox.put(replace(NEWS, id="n2", time=now_ny()))
        for _ in range(120):
            await asyncio.sleep(1)
            bare.append(not r.stops)

    r.until(FRIDAY + timedelta(hours=1, minutes=3), meanwhile=loses)
    assert 1 <= sum(bare) <= 15 and r.held == {"XYZ": 19} and len(r.stops) == 1


def unanswered(client, method, symbol="XYZ", tries=()):
    """That client method knows nothing about ``symbol`` until the returned function is called.
    ``tries``: a list that gets the time of each call about it."""
    real = getattr(client, method)

    async def nothing(asked, *args, **kwargs):
        if asked != symbol:
            return await real(asked, *args, **kwargs)
        if isinstance(tries, list):
            tries.append(now_ny())
        return None

    setattr(client, method, nothing)
    return lambda: setattr(client, method, real)


def test_a_stock_that_could_not_be_looked_up_is_looked_at_again(tmp_path):
    """The backend restarts halfway through the morning's filings: the rest of them isn't lost."""
    r = Run(tmp_path, [day(100)], passes())

    async def restarts(algo):
        answers = unanswered(algo.backend, "contract_info")
        await until(FRIDAY + timedelta(minutes=6))
        assert r.looks() == [("XYZ", "XYZ can't be looked up right now.")] and r.waiting == ["n1"]
        answers()

    r.until(FRIDAY + timedelta(minutes=21), meanwhile=restarts)
    assert [a[2] for a in r.asked()] == ["pass_event"] and r.waiting == []


@pytest.mark.parametrize(
    "why, asked, says",
    [
        (NotNow("The spread is too wide."), ["pass_event"], "waits: The spread is too wide."),
        (Refused("XYZ costs 4.99."), [], "the model wasn't asked: XYZ costs 4.99."),
    ],
)
def test_a_study_that_could_not_start_is_made_up_for_if_it_may_later(
    tmp_path, log, why, asked, says
):
    """The stock is fine at the look and isn't a moment later, when the model would be asked."""
    r = Run(tmp_path, [day(100)], passes())

    async def widens(algo):
        await until(FRIDAY + timedelta(minutes=1))
        real, calls = algo.account.screen, []

        async def screen(symbol):
            calls.append(symbol)
            if len(calls) == 2:
                raise why
            return await real(symbol)

        algo.account.screen = screen

    r.until(FRIDAY + timedelta(minutes=21), meanwhile=widens)
    assert [a[2] for a in r.asked()] == asked and len(r.looks()) == 1 + len(asked)
    assert f"Fri 09:35:00 [XYZ] {says}" in log and r.waiting == []
    assert [x[:9] for x in log if " study: " in x] == ["Fri 09:50"] * len(asked)


def test_news_on_a_halted_stock_it_holds_is_reviewed_when_trading_resumes(tmp_path, log):
    """Bad news often comes out while the stock is halted. The other news isn't held up by it."""
    close = reply(("close_position", {"reason": "The outlook was cut."}))
    r = Run(tmp_path, [day(100)], opens(), close)
    bad = replace(NEWS, id="n2", time=FRIDAY + timedelta(hours=1), title="XYZ cuts its outlook")
    seen = []

    async def halt(algo):
        await until(bad.time)
        resumes = unanswered(algo.backend, "quote")
        r.inbox.put(bad)
        await until(bad.time + timedelta(minutes=5))
        r.inbox.put(replace(bad, id="n3", symbol="ABC"))
        await until(bad.time + timedelta(minutes=20))
        seen.append(("n2" in r.waiting, r.looks()[-1][0], r.held))
        resumes()

    r.until(bad.time + timedelta(minutes=22), meanwhile=halt)
    assert seen == [(True, "ABC", {"XYZ": 19})]
    assert [a[::2] for a in r.asked()] == [("study", "open_position"), ("review", "close_position")]
    assert r.held == {} and r.stops == []
    assert len([x for x in log if "waits" in x]) == 1  # not a line a minute


def test_a_daily_review_without_a_price_is_made_up_for(tmp_path):
    r, tries = Run(tmp_path, [day(100), day(101, MONDAY)], opens(), KEEP), []

    async def halt(algo):
        await until(MONDAY)
        resumes = unanswered(algo.backend, "quote", tries=tries)
        await until(MONDAY + timedelta(hours=2))
        assert len(r.api.requests) == 1
        resumes()

    r.until(MONDAY + timedelta(hours=2, minutes=2), meanwhile=halt)
    assert [a[0] for a in r.asked()] == ["study", "review"]
    assert 80 <= len(tries) <= 90  # once a minute from 10:00 on


def test_a_decision_to_close_is_carried_out_the_same_day(tmp_path, log):
    """Nothing trades just then. The model settles for keeping it, but it wanted out."""
    close = reply(("close_position", {"reason": "The outlook was cut."}))
    r = Run(tmp_path, [day(100)], opens(hold_days=5), close, KEEP)
    bad = replace(NEWS, id="n2", time=FRIDAY + timedelta(hours=1), title="XYZ cuts its outlook")
    seen = []

    async def halt(algo):
        await until(bad.time)
        real = algo.backend.fill_limit

        async def no_fill(*args, **kwargs):
            return {"filled": 0, "orderId": 99}

        algo.backend.fill_limit = no_fill
        r.inbox.put(bad)
        await until(bad.time + timedelta(minutes=5))
        algo.backend.fill_limit = real
        seen.append((r.held, len(r.stops), Book(algo.account.book.path).positions["XYZ"].close_by))
        await until(FRIDAY.replace(hour=15, minute=49))
        seen.append(r.held)

    r.until(FRIDAY.replace(hour=15, minute=51), meanwhile=halt)
    assert seen == [({"XYZ": 19}, 1, "2026-11-13"), {"XYZ": 19}]
    assert r.asked()[-1][::2] == ("review", "keep_position")
    assert r.held == {} and r.stops == [] and any("(last day)" in x for x in log)


def test_a_model_that_thinks_does_not_hold_up_a_stop(tmp_path, log, monkeypatch):
    """Four minutes of thinking while the price falls through the stop: the closed position is noticed
    within the watch's 15 seconds, not after the thinking."""
    more = replace(NEWS, id="n2", time=FRIDAY + timedelta(minutes=28))
    falls = [day(100, count=30), day(95, FRIDAY + timedelta(minutes=30), 60)]
    r = Run(tmp_path, falls, opens(), KEEP)
    paid = Claude._paid

    async def slow(self, run_id, request):
        answer = await paid(self, run_id, request)
        return answer | {"seconds": 240.0 if len(r.api.requests) == 2 else 1.0}

    monkeypatch.setattr(Claude, "_paid", slow)

    async def later(algo):
        await until(more.time)
        r.inbox.put(more)

    r.until(FRIDAY + timedelta(minutes=40), meanwhile=later)
    assert [a[0] for a in r.asked()] == ["study", "review"]
    exited, thought = (next(x for x in log if text in x) for text in ("exited", "review: kept"))
    assert exited[:12] < "Fri 10:00:20" and thought[:12] > "Fri 10:01:30"


def test_an_api_that_is_down_for_an_hour_loses_no_news(tmp_path, log):
    """Calls that never got through cost nothing, so they don't count."""
    r = Run(tmp_path, [day(100)], *[529] * 60)
    r.until(FRIDAY + timedelta(minutes=50))
    assert {a[2][:16] for a in r.asked()} == {"Claude API error"} and r.waiting == ["n1"]
    assert len(r.asked()) == 6  # from 9:35 on, after 1, 2, 4, 8 and 15 minutes: not every minute
    r.api.script = [passes()]
    r.until(FRIDAY + timedelta(hours=2), start=FRIDAY + timedelta(minutes=50))
    assert r.asked()[-1][2] == "pass_event" and r.waiting == []


def test_a_sign_in_that_ends_keeps_the_news_until_the_next_one(tmp_path):
    r = Run(tmp_path, [day(100)], 401, 401, passes())
    r.until(FRIDAY + timedelta(minutes=30))
    assert [a[2][:16] for a in r.asked()] == ["Claude API error"] * 2 + ["pass_event"]


def test_a_question_that_fails_after_a_paid_answer_is_not_asked_for_ever(tmp_path):
    half = [reply("Hm."), 529]  # an answer without a decision, then nothing
    r = Run(tmp_path, [day(100)], *half * 9)
    r.until(FRIDAY + timedelta(hours=2))
    assert len(r.asked()) == module.TRIES and r.waiting == []


def test_a_bug_while_studying_does_not_repeat_for_ever(tmp_path, log, monkeypatch):
    async def broken(self, event):
        raise KeyError("close")

    monkeypatch.setattr(module.Desk, "study", broken)
    r = Run(tmp_path, [day(100)])
    r.until(FRIDAY + timedelta(minutes=30))
    errors = [x for x in log if "think error" in x]
    assert len(errors) == module.TRIES and "given up" in errors[-1]


def test_news_that_cannot_be_filed_away_is_not_studied_for_ever(tmp_path, monkeypatch):
    """A full disk, say: every study costs money."""
    r = Run(tmp_path, [day(100)], *[passes()] * 9)
    monkeypatch.setattr(r.inbox, "aside", lambda *args: None)
    r.until(FRIDAY + timedelta(hours=2))
    assert len(r.api.requests) == module.TRIES


def test_the_other_algos_stocks_are_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "EXCLUDE", frozenset({"XYZ"}))
    r = Run(tmp_path, [day(100)])
    r.until(FRIDAY + timedelta(minutes=10))
    assert r.api.requests == [] and r.waiting == []
    assert r.looks() == [("XYZ", "XYZ is traded by another strategy.")]


def test_a_lasting_error_is_logged_once(tmp_path, log):
    r = Run(tmp_path, [day(100)])

    async def breaks(algo):
        await until(FRIDAY + timedelta(minutes=5))

        async def fails():
            raise KeyError("shares")

        algo.account.sync = fails

    r.until(FRIDAY + timedelta(minutes=30), meanwhile=breaks)
    assert len([x for x in log if "watch error: KeyError: 'shares'" in x]) == 1


def test_news_waits_when_the_day_s_money_is_spent(tmp_path, log):
    r = Run(tmp_path, [day(100)], cap=0.0)
    r.until(FRIDAY + timedelta(hours=1))
    assert r.api.requests == [] and r.waiting == ["n1"]
    assert len([x for x in log if "paused: $0 spent" in x]) == 1


def test_news_waits_while_prices_are_delayed(tmp_path):
    r = Run(tmp_path, [day(100)])

    async def delayed(algo):
        async def no():
            return False

        algo.backend.market_data_live = no

    r.until(FRIDAY + timedelta(hours=1), meanwhile=delayed)
    assert r.api.requests == [] and r.waiting == ["n1"]


def test_a_restart_goes_on_where_it_was(tmp_path, log):
    r = Run(tmp_path, [day(100), day(101, MONDAY)], opens(), KEEP)
    r.until(FRIDAY + timedelta(hours=1))
    before = r.stops
    assert r.held == {"XYZ": 19} and len(before) == 1  # stopped: the stop stays
    r.until(MONDAY + timedelta(hours=1), start=MONDAY)
    r.until(MONDAY + timedelta(hours=2), start=MONDAY + timedelta(hours=1, minutes=5))  # and again
    assert r.held == {"XYZ": 19} and r.stops == before
    assert [a[0] for a in r.asked()] == ["study", "review"]  # one review a day, restarts included
    assert any("holding XYZ" in x for x in log)


def test_a_last_day_it_slept_through_is_made_up_for(tmp_path, log):
    r = Run(tmp_path, [day(100), day(101, MONDAY), day(102, TUESDAY)], opens(hold_days=1))
    r.until(FRIDAY + timedelta(hours=1))
    r.until(TUESDAY + timedelta(minutes=2), start=TUESDAY)
    assert r.held == {} and any(x.startswith("Tue 09:30") and "(last day)" in x for x in log)


def test_stop_and_flatten_closes_at_any_hour(tmp_path, log):
    r = Run(tmp_path, [day(100), day(100, FRIDAY.replace(hour=16, minute=0), 60)], opens())
    flat = []

    async def flatten(algo):
        flat.append(await flatten_until_flat(algo, module.log))

    r.until(FRIDAY.replace(hour=16, minute=20), ending=flatten)
    assert flat == [True] and r.held == {} and r.stops == []


@pytest.mark.parametrize(
    "health, why",
    [
        ({"mode": "live_trading"}, "there are no limits for a live_trading account"),
        ({"mode": None}, "the backend isn't connected to TWS"),
    ],
)
def test_it_does_not_start_on_the_wrong_account(tmp_path, log, monkeypatch, health, why):
    real = trader.BackendClient.get

    async def get(self, path, *args, **kwargs):
        return health if path == "/health" else await real(self, path, *args, **kwargs)

    monkeypatch.setattr(trader.BackendClient, "get", get)
    r = Run(tmp_path, [day(100)])
    assert r.until(FRIDAY + timedelta(minutes=10)) is True  # it ended by itself
    assert any(f"not started: {why}" in x for x in log) and r.api.requests == []


def no_access(monkeypatch):
    async def problem(self, models):
        return "no Claude API access"

    monkeypatch.setattr(Claude, "problem", problem)


def test_it_asks_for_both_models_before_it_starts(tmp_path, monkeypatch):
    asked = []

    async def problem(self, models):
        asked.extend(models)

    monkeypatch.setattr(Claude, "problem", problem)
    Run(tmp_path, [day(100)], news=()).until(FRIDAY + timedelta(minutes=1))
    assert set(asked) == {config.TRIAGE, config.TRADER}


def test_without_access_to_claude_it_does_not_start(tmp_path, log, monkeypatch):
    no_access(monkeypatch)
    r = Run(tmp_path, [day(100)])
    assert r.until(FRIDAY + timedelta(minutes=10)) is True
    assert [x[13:] for x in log] == ["not started: no Claude API access"]


def test_without_access_to_claude_what_it_holds_is_still_watched(tmp_path, log, monkeypatch):
    """The sign-in ran out while it held a position: its stop and its last day don't need a model."""
    r = Run(tmp_path, [day(100), day(101, MONDAY)], opens(hold_days=1))
    r.until(FRIDAY + timedelta(hours=1))
    no_access(monkeypatch)
    r.until(MONDAY.replace(hour=16, minute=30), start=MONDAY)
    assert r.held == {} and r.stops == [] and len(r.api.requests) == 1
    assert any("think error: no Claude API access. Only watching XYZ" in x for x in log)
    assert any(x.startswith("Mon 15:50") and "(last day)" in x for x in log)


def test_no_access_is_told_from_a_bug(tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    problem = asyncio.run(Claude(Journal(tmp_path)).problem((config.TRADER,)))
    assert problem == "no Claude API access: sign in or set ANTHROPIC_API_KEY"


# --- which news it studies ---


def piece(symbol, id_=None, minutes=-30):
    out = FRIDAY + timedelta(minutes=minutes)
    return replace(NEWS, id=id_ or symbol, symbol=symbol, time=out)


def town(tmp_path, **prices):
    """Several stocks that closed at 100 yesterday, each with its price today."""
    for symbol, price in prices.items():
        market(tmp_path, [day(price)], symbol)
    return tuple(piece(symbol) for symbol in prices)


def test_the_stock_that_moved_most_is_studied_first(tmp_path):
    news = town(tmp_path, CALM=100.5, JUMP=109, FALL=93)
    r = Run(tmp_path, [day(100)], *[passes()] * 3, news=news)
    r.until(FRIDAY + timedelta(minutes=20))
    symbols = re.findall(r"News about (\w+)", json.dumps(r.api.requests))
    assert symbols == ["JUMP", "FALL", "CALM"]
    moved = dict(r.looks())
    assert moved == pytest.approx({"JUMP": 4.5, "FALL": 3.5, "CALM": 0.25}, abs=0.1)


def test_once_no_position_can_be_opened_nothing_is_studied(tmp_path, log, monkeypatch):
    limits = replace(config.TRADE_LIMITS["paper_trading"], entries_per_day=1)
    monkeypatch.setitem(config.TRADE_LIMITS, "paper_trading", limits)
    news = town(tmp_path, JUMP=109, FALL=93)
    r = Run(tmp_path, [day(100)], opens(), news=news)
    r.until(FRIDAY + timedelta(hours=2))
    assert list(r.held) == ["JUMP"] and len(r.api.requests) == 1 and r.waiting == ["FALL"]
    said = [x for x in log if "news waits (1): Today's 1 new positions are used up." in x]
    assert len(said) == 1


def test_a_stock_that_cannot_be_traded_costs_nothing(tmp_path, monkeypatch):
    """Under $5, and one that hardly moves any more because it is being bought."""
    news = town(tmp_path, PENNY=3, STILL=100)
    still = {"open": 100, "high": 100.2, "low": 99.9, "close": 100}
    r = Run(tmp_path, [day(100)], news=news)
    real = trader.BackendClient.history

    async def history(self, symbol, *args, **kwargs):
        bars = await real(self, symbol, *args, **kwargs)
        return [b | still for b in bars] if symbol == "STILL" else bars

    monkeypatch.setattr(trader.BackendClient, "history", history)
    r.until(FRIDAY + timedelta(minutes=30))
    assert r.api.requests == [] and r.waiting == []
    looks = dict(r.looks())
    assert "under the 5 minimum" in looks["PENNY"] and "moves only 0.3% a day" in looks["STILL"]


def test_a_spread_too_wide_at_the_open_is_looked_at_again(tmp_path):
    r = Run(tmp_path, [day(100)], passes())

    async def wide(algo):
        real = algo.backend.quote

        async def quote(symbol):
            got = await real(symbol)
            return (
                got | {"bid": 99.0, "ask": 101.0}
                if now_ny() < FRIDAY + timedelta(minutes=30)
                else got
            )

        algo.backend.quote = quote

    r.until(FRIDAY + timedelta(minutes=45), meanwhile=wide)
    looks = r.looks()
    assert ["too wide" in str(why) for _, why in looks] == [True, True, False]  # 9:35, 9:50, 10:05
    assert [a[2] for a in r.asked()] == ["pass_event"]


def test_one_odd_stock_does_not_hold_up_the_others(tmp_path, log, monkeypatch):
    news = town(tmp_path, ODD=100, JUMP=109)
    r = Run(tmp_path, [day(100)], passes(), news=news)
    real = trader.Account.screen

    async def screen(self, symbol):
        if symbol == "ODD":
            raise ZeroDivisionError("no volume")
        return await real(self, symbol)

    monkeypatch.setattr(trader.Account, "screen", screen)
    r.until(FRIDAY + timedelta(minutes=30))
    assert len(r.api.requests) == 1 and r.waiting == ["ODD"]
    assert len([x for x in log if "[ODD] look error: ZeroDivisionError" in x]) == 1


# --- collecting news ---


class Source:
    """The SEC: ``filings`` appear at their time; a read of one named in ``broken`` fails."""

    def __init__(self, *events, broken=()):
        self.events, self.broken = events, broken
        self.polls, self.read_ids = [], []

    async def filings(self, since):
        self.polls.append((now_ny(), since))
        listed = [e for e in self.events if since < e.time <= now_ny()]
        return [Filing(replace(e, text=""), f"/{e.id}", "8-K") for e in listed]

    async def read(self, filing):
        self.read_ids.append(filing.event.id)
        if filing.event.id in self.broken:
            raise httpx.ConnectError("no route")
        return next(e for e in self.events if e.id == filing.event.id)

    async def aclose(self):
        pass


def test_filings_are_collected_from_six_and_studied_after_the_open(tmp_path):
    source = Source(piece("XYZ", "early", -180), piece("XYZ", "late", 60))
    r = Run(tmp_path, [day(100)], passes(), passes(), news=(), source=source)
    r.until(FRIDAY + timedelta(hours=2), start=FRIDAY.replace(hour=5))
    assert [a[1] for a in r.asked()] == ["early", "late"]
    assert source.read_ids == ["early", "late"]  # each read once
    first, since = source.polls[0]
    assert f"{first:%H:%M}" == "06:00" and f"{since:%a %H:%M}" == "Thu 15:45"
    assert source.polls[-1][1] > FRIDAY + timedelta(hours=1)  # not the whole day again


def test_filings_on_the_other_algos_stocks_are_not_even_read(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "EXCLUDE", frozenset({"XYZ"}))
    source = Source(piece("XYZ"))
    r = Run(tmp_path, [day(100)], news=(), source=source)
    r.until(FRIDAY + timedelta(minutes=10))
    assert source.polls and source.read_ids == [] and r.waiting == []


def test_nothing_is_collected_at_night_or_on_a_weekend(tmp_path):
    source = Source()
    r = Run(tmp_path, [day(100)], news=(), source=source)
    r.until(MONDAY.replace(hour=5), start=FRIDAY.replace(hour=21))
    assert {f"{at:%a %H}" for at, _ in source.polls} == {"Fri 21", "Fri 22"}


def test_a_filing_that_cannot_be_read_does_not_hold_up_the_others(tmp_path):
    source = Source(piece("XYZ", "bad"), piece("XYZ", "good"), broken=("bad",))
    r = Run(tmp_path, [day(100)], passes(), news=(), source=source)
    r.until(FRIDAY + timedelta(hours=2))
    assert [a[1] for a in r.asked()] == ["good"] and source.read_ids.count("bad") == module.TRIES


def test_a_filing_without_text_is_left_alone(tmp_path):
    """Only a PDF or pictures: nothing to study, and no reason to ask for it again every minute."""
    source = Source(replace(piece("XYZ", "pdf", minutes=-5), text=""), piece("XYZ", "good"))
    r = Run(tmp_path, [day(100)], passes(), news=(), source=source)
    r.until(FRIDAY + timedelta(hours=1))
    assert [a[1] for a in r.asked()] == ["good"] and source.read_ids.count("pdf") == 1


def test_when_nothing_can_be_read_it_waits_a_quarter_of_an_hour(tmp_path, log):
    ids = ("a", "b", "c", "d")
    source = Source(*(piece("XYZ", i) for i in ids), broken=ids)
    r = Run(tmp_path, [day(100)], news=(), source=source)
    r.until(FRIDAY + timedelta(minutes=20))
    assert [f"{at:%H:%M}" for at, _ in source.polls][:2] == ["09:30", "09:45"]
    assert source.read_ids[:3] == ["a", "b", "c"]
    assert len([x for x in log if "collect error: ConnectError" in x]) == 1


def test_without_a_contact_line_no_news_is_collected(tmp_path, log):
    r = Run(tmp_path, [day(100)], news=())
    r.until(FRIDAY + timedelta(minutes=1))
    assert any("no news is collected: SEC_USER_AGENT isn't set" in x for x in log)


def test_the_simulator_never_asks_the_real_sec(tmp_path, monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "somebody")
    r = Run(tmp_path, [day(100)], news=())
    seen = []

    async def look(algo):
        seen.append(algo.news)

    r.until(FRIDAY + timedelta(minutes=1), meanwhile=look)
    assert seen == [None]


# --- the inbox ---


@pytest.mark.parametrize(
    "now, since",
    [
        ("2026-12-22 09:00", "2026-12-21 15:45"),
        ("2026-12-22 15:44", "2026-12-21 15:45"),
        ("2026-12-22 15:45", "2026-12-22 15:45"),
        ("2026-12-21 10:00", "2026-12-18 15:45"),  # Monday: since Friday
        ("2026-12-19 12:00", "2026-12-18 15:45"),
        ("2026-12-24 12:44", "2026-12-23 15:45"),
        ("2026-12-28 09:35", "2026-12-24 12:45"),  # after the half day before Christmas
    ],
)
def test_news_counts_for_one_trading_day(now, since):
    when = datetime.strptime(now, "%Y-%m-%d %H:%M").replace(tzinfo=NY)
    assert f"{fresh_since(when):%Y-%m-%d %H:%M}" == since


def test_the_inbox_puts_old_and_unreadable_news_aside(tmp_path):
    inbox = Inbox(tmp_path)
    old = replace(NEWS, id="old", time=FRIDAY - timedelta(days=5))
    assert inbox.put(old) and inbox.put(NEWS) and not inbox.put(NEWS)
    (tmp_path / "0-broken.json").write_text('{"id": "x"')
    (tmp_path / "1-naive.json").write_text(json.dumps({"id": "y", "time": "2026-11-13T09:00:00"}))
    assert inbox.waiting(FRIDAY) == [NEWS]
    aside = {p.parent.name: p.name for p in tmp_path.rglob("*.json") if p.parent != tmp_path}
    assert set(aside) == {"too_old", "unreadable"} and len(list(tmp_path.glob("*.json"))) == 1


# --- the platform around it ---


def test_the_alerts_see_every_serious_line_of_its_log():
    """The Discord notifier posts an algo's lines that read as errors. A reworded one would go unseen."""
    from app.services.algos.algo_service import classify

    root = Path(module.__file__).parents[1]
    files = (root / "agents/account.py", root / "agents/trader.py", Path(module.__file__))
    said = re.findall(r'log\(\s*f?"([^"]*error[^"]*)"', "".join(f.read_text() for f in files))
    assert len(said) == 6, "a serious line lost the word error, or there is a new one: count it"
    assert {classify(line) for line in said} == {"error"}
    for line in ("watch error: WrongAccount: set up for paper", "[XYZ] study failed: Claude API"):
        assert classify(line) == "error"


def test_the_log_says_what_it_decided_and_why(tmp_path, log):
    """In the model's words, which may hold any of the words the alerts look for."""
    from app.services.algos.algo_service import classify

    grim = "Two trials failed; the stop\n is closed, an error."
    r = Run(tmp_path, [day(100)], passes(direction="down", chance=0.62, reason=grim), 400)
    r.inbox.put(replace(EARLY, id="n2", time=EARLY.time + timedelta(minutes=5)))
    r.until(FRIDAY + timedelta(minutes=10))
    told = [x[13:] for x in log if "study" in x]
    assert told[0] == "looked at the stocks of 2 filings: 2 to study"
    assert told[1] == (
        "[XYZ] study: passed, down 62% over 5 days. Two trials failed; the stop is closed, an error."
    )
    assert told[2].startswith("[XYZ] study failed: Claude API error")
    assert [classify(x) for x in told] == ["info", "info", "error"]
    assert classify("[XYZ] sort: routine. A failed vote; the stop is closed, an error.") == "info"


def test_it_can_be_started_as_a_program(tmp_path):
    """Start runs the script: only its own folder is on the path then, not backend/ as in the tests."""
    env = {**os.environ, "PYTHONPATH": str(Path(module.__file__).parent)}
    code = "import agent_desk_algo, sys; assert 'app.core.config' in sys.modules"  # .env is read
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env)
    assert done.returncode == 0


def test_the_card_starts_it_with_the_other_algos_stocks_excluded():
    from app.core.orders.order_tags import algo_ref, paper_only
    from app.services.algos.algo_service import ALGOS, PAPER_EXCLUDE

    entry = next(a for a in ALGOS if a["key"] == module.KEY)
    assert paper_only(algo_ref(entry["key"])) and entry["stage"] == "idea"
    assert entry["run_env"] == {"AGENT_EXCLUDE": PAPER_EXCLUDE}
    # The Start dialog says what a day can cost, with the amount that is really the limit.
    most, root = config.DEFAULT_DAILY_USD, Path(__file__).resolve().parents[3]
    assert f"up to ${most} a day for Claude" in entry["costs"]
    assert f"# AGENT_DAILY_USD={most}\n" in (root / ".env.example").read_text()
    assert f"`AGENT_DAILY_USD` (default {most})" in (root / "backend/agents/README.md").read_text()
    assert f"`AGENT_DAILY_USD`     | `{most}` ($" in (root / "backend/algo/README.md").read_text()


def test_the_morning_check_does_not_expect_an_idea_to_run():
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    import preflight

    rows = [
        {"key": "orb", "stage": "paper", "running": True},
        {"key": "agent_desk", "stage": "idea"},
    ]
    assert preflight.check_algos(rows)[0][0] == preflight.OK
    rows[0]["running"] = False
    assert "not running: orb" in preflight.check_algos(rows)[0][1]


def test_a_flatten_that_couldnt_close_puts_its_stops_back(tmp_path, log):
    """What ``flatten_until_flat`` asks for when it gives up; a stock that isn't the agent's gets none."""
    r, got = Run(tmp_path, [day(100)], opens()), []

    async def restore(algo):
        holding = algo.account.book.positions["XYZ"]
        await algo.backend.cancel(holding.stop_id)
        got.append(await algo.restore_stops({"XYZ": holding.shares, "ABC": 5}))
        got.append(holding.stop)

    r.until(FRIDAY + timedelta(hours=1), ending=restore)
    restored, level = got
    assert restored == {"XYZ": f"stop at {level:.2f}", "ABC": None}
    assert r.stops == [(r.held["XYZ"], level)]


def test_a_flatten_before_there_is_an_account_does_nothing():
    asyncio.run(module.AgentDeskAlgo.flatten_owned(object.__new__(module.AgentDeskAlgo)))
