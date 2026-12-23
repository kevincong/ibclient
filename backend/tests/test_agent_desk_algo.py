"""The agent's own process (algo/agent_desk_algo.py): days on the simulated market with scripted answers
in place of the model's. What it does without being asked: stops, last days, one review a day, news in
order, and stopping when it should."""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import agent_desk_algo as module
import pytest
from backtest import vclock

from agents import config
from agents.inbox import Inbox
from agents.journal import Journal
from agents.llm import Claude
from app.core.market_calendar import NY, now_ny
from tests.test_agents_core import Api, reply
from tests.test_agents_workflow import FRIDAY, MONDAY, NEWS, day, market, opens, passes, until
from utils.runtime import flatten_until_flat

TUESDAY = MONDAY + timedelta(days=1)
KEEP = reply(("keep_position", {"reason": "Nothing changed."}))
EARLY = replace(NEWS, time=FRIDAY - timedelta(minutes=30))


class Run:
    """``Run(...).until(when)``: the process from Friday 9:30 on; ``meanwhile`` runs beside it."""

    def __init__(self, tmp_path, sessions, *script, news=(EARLY,), cap=5.0):
        self.path, self.backend, self.cap = tmp_path, market(tmp_path, sessions), cap
        self.api, self.logs = Api(*script, simulated=True), []
        self.inbox = Inbox(tmp_path / "inbox")
        for event in news:
            assert self.inbox.put(event)

    def algo(self):
        claude = Claude(Journal(self.path / "journal"), cap_usd=self.cap, client=self.api.client)
        algo = module.AgentDeskAlgo(claude, self.inbox)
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

    def asked(self):
        j = Journal(self.path / "journal")
        return [(r["kind"], r["event"], r["reason"]) for r in j.read("runs.jsonl", j._today())]

    def said(self, text):
        return [line for line in self.logs if text in line]


@pytest.fixture(autouse=True)
def log(monkeypatch):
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
    (line,) = [x for x in log if "exited" in x]
    assert (
        line.startswith("Tue 15:50")
        and "(last day)" in line
        and f"realized={trip.pnl:+.2f}" in line
    )
    assert [x[:9] for x in log if " review: " in x] == ["Mon 10:00", "Tue 10:00"]


def test_news_waits_for_the_market_and_is_taken_in_order(tmp_path):
    late = replace(EARLY, id="n2", time=EARLY.time + timedelta(minutes=5))
    r = Run(tmp_path, [day(100)], passes(), passes(), news=(late, EARLY))
    seen = []

    async def before_the_open(algo):
        await until(FRIDAY + timedelta(minutes=4))
        seen.append(len(r.api.requests))

    r.until(FRIDAY + timedelta(minutes=10), meanwhile=before_the_open)
    assert seen == [0] and [a[1] for a in r.asked()] == ["n1", "n2"]
    assert r.inbox.next(FRIDAY) is None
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
    exited, thought = (next(x for x in log if text in x) for text in ("exited", "review: decided"))
    assert exited[:12] < "Fri 10:00:20" and thought[:12] > "Fri 10:01:30"


def test_an_api_that_is_down_for_an_hour_loses_no_news(tmp_path, log):
    """Calls that never got through cost nothing, so they don't count."""
    r = Run(tmp_path, [day(100)], *[529] * 60)
    r.until(FRIDAY + timedelta(minutes=50))
    assert {a[2][:16] for a in r.asked()} == {"Claude API error"} and r.inbox.next(FRIDAY)
    assert len(r.asked()) == 6  # from 9:35 on, after 1, 2, 4, 8 and 15 minutes: not every minute
    r.api.script = [passes()]
    r.until(FRIDAY + timedelta(hours=2), start=FRIDAY + timedelta(minutes=50))
    assert r.asked()[-1][2] == "pass_event" and r.inbox.next(FRIDAY) is None


def test_a_sign_in_that_ends_keeps_the_news_until_the_next_one(tmp_path):
    r = Run(tmp_path, [day(100)], 401, 401, passes())
    r.until(FRIDAY + timedelta(minutes=30))
    assert [a[2][:16] for a in r.asked()] == ["Claude API error"] * 2 + ["pass_event"]


def test_a_question_that_fails_after_a_paid_answer_is_not_asked_for_ever(tmp_path):
    half = [reply("Hm."), 529]  # an answer without a decision, then nothing
    r = Run(tmp_path, [day(100)], *half * 9)
    r.until(FRIDAY + timedelta(hours=2))
    assert len(r.asked()) == module.TRIES and r.inbox.next(FRIDAY) is None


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
    monkeypatch.setattr(r.inbox, "done", lambda event: None)
    r.until(FRIDAY + timedelta(hours=2))
    assert len(r.api.requests) == module.TRIES


def test_the_other_algos_stocks_are_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "EXCLUDE", frozenset({"XYZ"}))
    r = Run(tmp_path, [day(100)], opens(), passes())
    r.until(FRIDAY + timedelta(minutes=10))
    answer = r.api.requests[1]["messages"][-1]["content"][0]["content"]
    assert answer == "XYZ is traded by another strategy." and r.held == {}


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
    assert r.api.requests == [] and r.inbox.next(FRIDAY).id == "n1"
    assert len([x for x in log if "paused: $0 spent" in x]) == 1


def test_news_waits_while_prices_are_delayed(tmp_path):
    r = Run(tmp_path, [day(100)])

    async def delayed(algo):
        async def no():
            return False

        algo.backend.market_data_live = no

    r.until(FRIDAY + timedelta(hours=1), meanwhile=delayed)
    assert r.api.requests == [] and r.inbox.next(FRIDAY).id == "n1"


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
    real = module.BackendClient.get

    async def get(self, path, *args, **kwargs):
        return health if path == "/health" else await real(self, path, *args, **kwargs)

    monkeypatch.setattr(module.BackendClient, "get", get)
    r = Run(tmp_path, [day(100)])
    assert r.until(FRIDAY + timedelta(minutes=10)) is True  # it ended by itself
    assert any(f"not started: {why}" in x for x in log) and r.api.requests == []


def no_access(monkeypatch):
    async def problem(self, models):
        return "no Claude API access"

    monkeypatch.setattr(Claude, "problem", problem)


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


# --- the inbox ---


def test_the_inbox_puts_old_and_unreadable_news_aside(tmp_path):
    inbox = Inbox(tmp_path)
    old = replace(NEWS, id="old", time=FRIDAY - timedelta(days=5))
    assert inbox.put(old) and inbox.put(NEWS) and not inbox.put(NEWS)
    (tmp_path / "0-broken.json").write_text('{"id": "x"')
    (tmp_path / "1-naive.json").write_text(json.dumps({"id": "y", "time": "2026-11-13T09:00:00"}))
    assert inbox.next(FRIDAY) == NEWS
    aside = {p.parent.name: p.name for p in tmp_path.rglob("*.json") if p.parent != tmp_path}
    assert set(aside) == {"too_old", "unreadable"} and len(list(tmp_path.glob("*.json"))) == 1


# --- the platform around it ---


def test_it_can_be_started_as_a_program(tmp_path):
    """Start runs the script: only its own folder is on the path then, not backend/ as in the tests."""
    env = {**os.environ, "PYTHONPATH": str(Path(module.__file__).parent)}
    done = subprocess.run([sys.executable, "-c", "import agent_desk_algo"], cwd=tmp_path, env=env)
    assert done.returncode == 0


def test_the_card_starts_it_with_the_other_algos_stocks_excluded():
    from app.core.order_tags import algo_ref, paper_only
    from app.services.algo_service import ALGOS, PAPER_EXCLUDE

    entry = next(a for a in ALGOS if a["key"] == module.KEY)
    assert paper_only(algo_ref(entry["key"])) and entry["stage"] == "idea"
    assert entry["run_env"] == {"AGENT_EXCLUDE": PAPER_EXCLUDE}


def test_the_morning_check_does_not_expect_an_idea_to_run():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import preflight

    rows = [
        {"key": "orb", "stage": "paper", "running": True},
        {"key": "agent_desk", "stage": "idea"},
    ]
    assert preflight.check_algos(rows)[0][0] == preflight.OK
    rows[0]["running"] = False
    assert "not running: orb" in preflight.check_algos(rows)[0][1]
