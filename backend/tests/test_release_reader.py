"""The Release Reader (algo/utils/release_reader.py, agents/release.py): which results releases Claude gets
to read, what it is shown, what is written down and what the calls came to. It never places an order."""

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from agents import config, score
from agents.events import Event
from agents.journal import Journal
from agents.llm import Claude
from agents.release import MAX_TEXT
from agents.sec import EVENT, Edgar, Filing
from app.core.market_calendar import NY
from tests.test_agents_core import Api, reply
from tests.test_agents_sec import CONTACT, SINCE, Sec, entry, feed
from utils import release_reader as module

TUE = datetime(2026, 12, 8, 9, 35, 5, tzinfo=NY)
EVENING = TUE.replace(hour=16, minute=5) - timedelta(days=1)
LISTED = {"stockType": "COMMON", "primaryExchange": "NYSE"}


def says(name="take_side", direction="up", chance=0.6, **more):
    said = {"direction": direction, "chance": chance, "results": "better", "outlook": "raised"}
    return reply((name, said | {"scope": "this company", "reason": "Orders doubled."} | more))


def filing(symbol, out=EVENING, items=("2.02", "9.01"), text="Revenue rose 40%."):
    event = Event(f"id-{symbol}-{out:%d%H%M}", symbol, out, "SEC 8-K", f"{symbol}: results", text)
    return Filing(event, "", EVENT, items)


class News:
    """The SEC's list; ``read`` gives a filing its text, or raises it."""

    def __init__(self, *filings):
        self.listed, self.asked, self.read_ones = list(filings), [], []

    async def filings(self, since, forms):
        self.asked.append((since, tuple(forms)))
        return self.listed

    async def read(self, one):
        self.read_ones.append(one.event.symbol)
        return one.event

    async def aclose(self):
        pass


@pytest.fixture
def world(broker, monkeypatch, tmp_path):
    """``world(news, *answers)``: the process at 9:35 on a Tuesday; ``jump(symbol, gap)`` makes a stock that
    closed at 100, moves 2% a day and opened ``gap`` away."""

    class World:
        now, logs = [TUE], []

        def jump(self, symbol, gap, close=100.0, volume=1e6, listed=LISTED):
            days = [TUE.date() - timedelta(days=n) for n in range(40, 0, -1)]
            days = [d for d in days if d.weekday() < 5]
            rows = [
                {"date": str(d), "open": close, "high": close * 1.01, "low": close * 0.99, "close": close, "volume": volume}
                for d in days
            ]  # fmt: skip
            start = close * (1 + gap)
            now = start * 1.01
            rows.append({"date": str(TUE.date()), "open": start, "high": now, "low": start, "close": now, "volume": 1e5})  # fmt: skip
            broker.history[symbol] = rows
            broker.contracts[symbol] = {"symbol": symbol, **listed}
            broker.quotes[symbol] = {"symbol": symbol, "bid": now - 0.01, "ask": now + 0.01, "last": now, "live": True}  # fmt: skip

        def start(self, news, *answers, cap=5.0):
            self.api = Api(*answers)
            claude = Claude(Journal(tmp_path / "journal"), cap_usd=cap, client=self.api.client)
            reader = module.ReleaseReader(claude, news)
            reader.backend.http = broker.client()
            return reader

        def cycles(self, reader, n=1, at=None):
            if at:
                self.now[0] = at

            async def go():
                for _ in range(n):
                    await reader._cycle()

            asyncio.run(go())

        def rows(self, name):
            return Journal(tmp_path / "journal").all(name)

    w = World()
    w.logs = []
    monkeypatch.setattr(module, "log", w.logs.append)
    monkeypatch.setattr(module, "RETRY_S", 0)
    for name in ("agents.release", "agents.account"):
        monkeypatch.setattr(f"{name}.now_ny", lambda: w.now[0])
    monkeypatch.setattr(module, "now_ny", lambda: w.now[0])
    monkeypatch.setattr(module.clock, "time", lambda: w.now[0].timestamp())
    w.now[0] = TUE
    w.jump("SPY", 0.001)
    return w


def asked(api):
    return [r["messages"][0]["content"].split()[2] for r in api.requests]


# ---- which ones


def test_the_large_gaps_are_read_the_largest_first(world, broker):
    for symbol, gap in (("SMALL", 0.029), ("BIG", -0.10), ("MID", 0.05)):
        world.jump(symbol, gap)
    news = News(filing("SMALL"), filing("BIG"), filing("MID"))
    reader = world.start(news, says(), says("stay_out", "down", 0.5))
    world.cycles(reader, 5)
    assert asked(world.api) == ["BIG", "MID"] == news.read_ones
    assert len(news.asked) == 1 and news.asked[0][1] == (EVENT,)
    assert news.asked[0][0] == EVENING.replace(hour=15, minute=45, second=0)
    told = {r["symbol"]: r for r in world.rows("events.jsonl")}
    assert told["SMALL"]["not_read"].endswith("daily ranges only")
    assert told["BIG"]["gap"] == pytest.approx(-0.10) and told["BIG"]["moved"] == pytest.approx(5.0, abs=0.1)  # fmt: skip


@pytest.mark.parametrize(
    ("one", "why"),
    [
        (dict(volume=1e5), "less than $20M traded a day"),
        (dict(close=4.0, volume=1e8), "costs less than $5"),
        (dict(listed={"stockType": "ETF", "primaryExchange": "ARCA"}), "not a listed company stock"),
        (dict(listed={"stockType": "COMMON", "primaryExchange": "PINK"}), "not a listed company stock"),
    ],
)  # fmt: skip
def test_stocks_nobody_could_trade_are_left_out(world, one, why):
    world.jump("XYZ", 0.10, **one)
    reader = world.start(News(filing("XYZ")))
    world.cycles(reader, 3)
    assert [r["not_read"] for r in world.rows("events.jsonl")] == [why]
    assert world.api.requests == []


@pytest.mark.parametrize(
    "one", [filing("XYZ", items=("8.01",)), filing("XYZ", out=TUE.replace(minute=31))], ids=["other news", "after the open"]
)  # fmt: skip
def test_only_results_from_before_the_open_count(world, one):
    world.jump("XYZ", 0.10)
    reader = world.start(News(one))
    world.cycles(reader, 3)
    assert world.api.requests == [] and world.rows("events.jsonl") == []


def test_a_company_that_filed_twice_is_read_once(world):
    world.jump("XYZ", 0.10)
    later = filing("XYZ", out=EVENING + timedelta(hours=1), text="The full release.")
    reader = world.start(News(filing("XYZ"), later), says())
    world.cycles(reader, 4)
    assert "The full release." in world.api.requests[0]["messages"][0]["content"]


@pytest.mark.parametrize(
    ("clock", "reads"), [((9, 34, 50), 0), ((9, 35, 0), 1), ((10, 59, 50), 1), ((11, 0, 0), 0)]
)
def test_the_hours(world, clock, reads):
    world.jump("XYZ", 0.10)
    reader = world.start(News(filing("XYZ")), *[says()] * reads)
    h, m, s = clock
    world.cycles(reader, 2, TUE.replace(hour=h, minute=m, second=s))
    assert len(world.api.requests) == reads


def test_delayed_prices_wait(world, monkeypatch):
    world.jump("XYZ", 0.10)
    live = [False]
    reader = world.start(News(filing("XYZ")), says())

    async def answer():
        return live[0]

    monkeypatch.setattr(reader.backend, "market_data_live", answer)
    world.cycles(reader, 2)
    assert world.api.requests == []
    live[0] = True
    world.cycles(reader, 2)
    assert len(world.api.requests) == 1


# ---- what it is shown, what is kept


def test_what_the_model_gets_to_see(world, broker, monkeypatch):
    world.jump("XYZ", -0.10)
    reader = world.start(News(filing("XYZ", text="x" * (MAX_TEXT + 500))), says())

    async def figures(symbol, quarters):
        return {"quarters": [{"end": "2026-09-30", "revenue": 1.234e9, "net_income": -45e6, "operating_cash": None}]}  # fmt: skip

    monkeypatch.setattr(reader.backend, "fundamentals", figures)
    world.cycles(reader)
    request = world.api.requests[0]
    said = request["messages"][0]["content"]
    assert "- opened -10.0% from yesterday's close, 5.0 times its average daily range" in said
    assert "- price 90.90, +1.0% since the open" in said
    assert "- the market (SPY): today" in said
    assert "- quarter to 2026-09-30: revenue $1.23bn, net income $-45m" in said
    assert f"(the first {MAX_TEXT} of its {MAX_TEXT + 500} characters)" in said
    assert [t["name"] for t in request["tools"]] == ["take_side", "stay_out"]
    assert (
        request["model"] == config.TRADER and "Nobody trades on it" in request["system"][0]["text"]
    )


def test_the_answer_is_written_down_and_nothing_is_ordered(world, broker):
    world.jump("XYZ", 0.10)
    reader = world.start(News(filing("XYZ")), says(direction="down", chance=0.62))
    world.cycles(reader, 3)
    [row] = world.rows("forecasts.jsonl")
    assert (row["kind"], row["side"], row["chance"], row["days"]) == ("release", -1, 0.62, 0)
    assert (row["said"], row["results"], row["outlook"]) == ("take_side", "better", "raised")
    assert row["gap"] == pytest.approx(0.10) and row["price"] == pytest.approx(111.1)
    assert row["market_price"] == pytest.approx(101.101)
    assert {r.method for r in broker.requests} == {"GET"}
    assert not any(r.url.path.startswith(("/orders", "/positions")) for r in broker.requests)


def test_a_restart_pays_for_nothing_twice(world):
    for symbol, gap in (("ONE", 0.10), ("TWO", 0.05)):
        world.jump(symbol, gap)
    news = News(filing("ONE"), filing("TWO"))
    world.cycles(world.start(news, says()))
    reader = world.start(news, says())
    world.cycles(reader, 4)
    assert asked(world.api) == ["TWO"]
    assert [r["symbol"] for r in world.rows("forecasts.jsonl")] == ["ONE", "TWO"]


def test_it_stops_when_the_days_money_is_spent(world):
    for n in range(4):
        world.jump(f"S{n}", 0.10 - n / 100)
    reader = world.start(News(*[filing(f"S{n}") for n in range(4)]), says(), says(), cap=0.012)
    world.cycles(reader, 8)
    spent = sum(r["cost_usd"] for r in world.rows("calls.jsonl"))
    assert 1 <= len(world.api.requests) <= 2 and spent >= 0.012
    assert any(line.startswith("paused: $0.012 spent on models today") for line in world.logs)


def test_an_api_that_is_down_is_asked_again_three_times_at_most(world):
    world.jump("XYZ", 0.10)
    reader = world.start(News(filing("XYZ")), 529, 529, says())
    world.cycles(reader, 5)
    assert len(world.rows("forecasts.jsonl")) == 1
    world.jump("ABC", 0.10)
    reader = world.start(News(filing("ABC")), *[529] * 3)
    world.cycles(reader, 6)
    assert world.api.script == [] and reader._left == []


def test_a_release_without_text_or_price_is_left_out(world, broker):
    for symbol, gap in (("BLANK", 0.12), ("HALTED", 0.11), ("XYZ", 0.10)):
        world.jump(symbol, gap)
    news = News(filing("BLANK", text=""), filing("HALTED"), filing("XYZ"))
    reader = world.start(news, says())
    world.cycles(reader)
    broker.quotes["HALTED"]["live"] = False
    world.cycles(reader, 4)
    assert asked(world.api) == ["XYZ"]
    assert [x for x in world.logs if "not read" in x] == [
        "[BLANK] not read: no text in the filing",
        "[HALTED] not read: no current price",
    ]


# ---- did it come true


def test_calls_are_measured_to_the_close_of_the_same_day(world, broker):
    for symbol, gap in (("UPS", 0.10), ("DOWNS", 0.08)):
        world.jump(symbol, gap)
    news = News(filing("UPS"), filing("DOWNS"))
    reader = world.start(news, says(chance=0.7), says("stay_out", "down", 0.55))
    world.cycles(reader, 3)
    for symbol, close in (("UPS", 113.0), ("DOWNS", 111.0), ("SPY", 101.101)):
        broker.history[symbol][-1] |= {"close": close, "high": max(close, 115.0), "low": 90.0}
    world.cycles(reader, 1, TUE.replace(hour=16, minute=14))
    assert world.rows("scores.jsonl") == []  # the day's bar isn't final yet
    world.cycles(reader, 2, TUE.replace(hour=16, minute=16))
    rows = {r["symbol"]: r for r in world.rows("scores.jsonl")}
    assert rows["UPS"]["stock"] == pytest.approx(113 / 111.1 - 1)
    assert rows["DOWNS"]["last"] == "2026-12-08" and rows["DOWNS"]["market"] == pytest.approx(0)
    assert "calls that ended: 2 more. Of 2 with a view so far, 50% came true (it said 62%)" in world.logs[-1]  # fmt: skip
    report = "\n".join(score.releases(reader.claude.journal))
    assert "Results releases read: 2." in report
    assert [line.split()[:5] for line in report.splitlines() if line.startswith("took a side")] == [
        ["took", "a", "side", "1", "100%"]
    ]
    assert "the gap goes on" in report
    assert score.report(reader.claude.journal, TUE.date())[0].startswith("Forecasts that ended: 0")


def test_there_is_no_report_without_releases(tmp_path):
    assert score.releases(Journal(tmp_path)) == []


# ---- the process, the feed, the dashboard


@pytest.mark.parametrize("why", ["contact", "claude"])
def test_it_does_not_start_without_what_it_needs(world, monkeypatch, why):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    reader = world.start(None if why == "contact" else News())

    async def problem(models):
        return "nobody is signed in"

    monkeypatch.setattr(reader.claude, "problem", problem)
    asyncio.run(asyncio.wait_for(reader.run(), 5))
    want = "SEC_USER_AGENT isn't set" if why == "contact" else "nobody is signed in"
    assert world.logs == [f"not started: {want}"]


def test_a_failed_cycle_is_logged_and_the_next_one_runs(world, monkeypatch):
    reader, seen = world.start(News()), []

    async def fine(models):
        return None

    async def cycle():
        seen.append(1)
        if len(seen) == 1:
            raise RuntimeError("a surprise")
        reader._running = False
        return 0

    monkeypatch.setattr(reader.claude, "problem", fine)
    monkeypatch.setattr(reader, "_cycle", cycle)
    asyncio.run(asyncio.wait_for(reader.run(), 5))
    assert len(seen) == 2 and world.logs[-1] == "cycle error: RuntimeError: a surprise"
    assert "places no orders" in world.logs[0]


def test_the_feed_can_be_asked_for_one_form_and_tells_the_items():
    sec = Sec(
        feed(entry(1, 1, "2026-12-22T16:10:00-05:00", "2.02", "9.01")), others={"6-K": [feed()]}
    )

    async def body(edgar: Edgar):
        return await edgar.filings(SINCE, (EVENT,))

    [found] = sec.run(body)
    assert found.items == ("2.02", "9.01") and CONTACT
    asked = [r.url.params["type"] for r in sec.requests if "browse-edgar" in str(r.url)]
    assert set(asked) == {"8-K"}


def test_its_calls_show_on_the_dashboards_card(world, monkeypatch, tmp_path):
    from app.services import agent_service

    world.jump("XYZ", 0.10)
    world.cycles(world.start(News(filing("XYZ")), says()), 2)
    monkeypatch.setattr(agent_service, "JOURNAL", tmp_path / "journal")
    shown = agent_service.decisions()
    [row] = shown["rows"]
    assert (row["said"], row["direction"], row["chance"], row["days"]) == ("called", "up", 0.6, 0)
    assert (shown["looked_at"], shown["tradable"]) == (1, 1) and row["title"] == "XYZ: results"
    json.dumps(shown)
