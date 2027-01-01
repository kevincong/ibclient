"""What the Release Reader does with a side it takes (algo/release_reader_algo.py): the whole process on the
simulated market, before the open, in the session, after the close and overnight, with scripted answers."""

import asyncio
from datetime import timedelta

import pytest
import release_reader_algo as module
from backtest.bars import DataStore
from backtest.sim import vclock

from agents import config
from agents.account import Holding, may_enter
from agents.events import Event
from agents.journal import Journal
from agents.llm import Claude
from agents.sec import EVENT, Filing
from app.core.market_calendar import now_ny
from tests.agent_desk.test_agents_core import Api, reply
from tests.agent_desk.test_agents_workflow import FRIDAY, MONDAY, market, until
from utils import BackendClient
from utils.runtime import flatten_until_flat

PRE = FRIDAY.replace(hour=4, minute=0)
CLOSE = FRIDAY.replace(hour=16, minute=0)
SEVEN = FRIDAY.replace(hour=7, minute=0)
# XYZ closed at 100 the day before and moves 2 a day.


def says(direction="up", chance=0.6, name="take_side"):
    said = {"direction": direction, "chance": chance, "results": "better", "outlook": "raised"}
    return reply((name, said | {"scope": "this company", "reason": "Orders doubled."}))


def results(out=SEVEN, symbol="XYZ"):
    return Filing(Event(f"r-{symbol}", symbol, out, "SEC 8-K", "Results", "Up 40%."), "", EVENT, ("2.02",))  # fmt: skip


class News:
    def __init__(self, *listed):
        self.listed = listed

    async def filings(self, since, forms):
        return [f for f in self.listed if since < f.event.time <= now_ny()]

    async def read(self, one):
        return one.event

    async def past_results(self, symbol):
        return []

    async def aclose(self):
        pass


@pytest.fixture(autouse=True)
def log(monkeypatch):
    lines = []
    monkeypatch.setattr(module, "log", lambda x: lines.append(f"{now_ny():%a %H:%M:%S} {x}"))

    async def fine(self, models):
        return None

    monkeypatch.setattr(Claude, "problem", fine)
    return lines


class Desk:
    """``prices``: (from, minutes, price) of XYZ. ``until`` runs the process from ``start`` on."""

    def __init__(self, tmp_path, prices, *answers, news=None, spy=None, **sim):
        market(tmp_path, spy or [(PRE, 16 * 60, 400), (MONDAY.replace(hour=4, minute=0), 16 * 60, 400)], "SPY")  # fmt: skip
        self.path, self.backend = tmp_path, market(tmp_path, prices)
        for name, value in sim.items():
            setattr(self.backend.market.params, name, value)
        self.api = Api(*answers, simulated=True)
        self.news = news or News(results())

    def until(self, when, start=SEVEN, meanwhile=None, ending=None):
        async def main():
            claude = Claude(Journal(self.path / "journal"), cap_usd=5, client=self.api.client)
            algo = module.ReleaseReader(claude, self.news)
            algo.backend.http = self.backend.client()
            running = asyncio.create_task(algo.run())
            beside = asyncio.create_task(meanwhile(algo)) if meanwhile else None
            await until(when)
            if beside:
                await beside
            if ending:
                await ending(algo)
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

        vclock.run(main(), start.timestamp())

    @property
    def held(self):
        return {s: p.qty for s, p in self.backend.broker.positions.items() if p.qty}

    @property
    def working(self):
        return [(o.type, o.action, o.quantity, o.stop, o.outside_rth) for o in self.backend.broker.live.values()]  # fmt: skip

    def rows(self, name):
        j = Journal(self.path / "journal")
        return j.read(name, j._today())


def whole_day(before, inside, after=None):
    return [(PRE, 330, before), (FRIDAY, 390, inside), (CLOSE, 240, after or inside)]


def test_before_the_open_to_the_close(tmp_path, log):
    """Out at 7:00, up from 100 to 110: bought before the open with a stop IB works there, sold at 15:50."""
    d = Desk(tmp_path, whole_day(110, 111), says())
    d.until(FRIDAY.replace(hour=7, minute=5))
    [(kind, action, shares, stop, outside)] = d.working
    assert d.held == {"XYZ": shares} and 8 <= shares <= 9  # $1,000 at about 110
    assert (kind, action, outside) == ("STP", "SELL", True) and stop == pytest.approx(104, abs=0.5)
    [order] = d.rows("orders.jsonl")
    assert order["ok"] and order["shares"] == shares and order["close_by"] == "2026-11-13"
    d.until(FRIDAY.replace(hour=16, minute=20), start=FRIDAY.replace(hour=7, minute=5))
    assert d.held == {} and d.working == [] and len(d.api.requests) == 1
    assert any(x.startswith("Fri 15:50") and "(last day)" in x for x in log)
    [row] = d.rows("scores.jsonl")
    assert row["session"] == "EXT" and row["last"] == "2026-11-13" and 0 < row["stock"] < 0.02


def test_after_the_close_until_the_next_one(tmp_path, log):
    """Out on Friday at 16:20, down 10%: sold short in the evening, held over the weekend with its stop, bought
    back on Monday at 15:50, and measured from the evening's price."""
    prices = [
        *whole_day(100, 100, 90),
        (MONDAY.replace(hour=4, minute=0), 330, 88),
        (MONDAY, 390, 87),
    ]
    late = CLOSE + timedelta(minutes=20)
    for symbol, price in (("XYZ", 100), ("SPY", 400)):  # Friday's own daily bar, seen on Monday
        bar = {"date": "2026-11-13", "volume": 5e6}
        bar |= dict.fromkeys(("open", "high", "low", "close"), price)
        DataStore(str(tmp_path / "bars")).save(symbol, [bar], "1day")
    d = Desk(tmp_path, prices, says("down"), news=News(results(late)))
    d.until(CLOSE + timedelta(hours=1), start=CLOSE)
    [(kind, action, shares, stop, outside)] = d.working
    assert d.held == {"XYZ": -shares} and (kind, action, outside) == ("STP", "BUY", True)
    assert stop > 95
    said = d.api.requests[0]["messages"][0]["content"]
    assert "until the close of Monday 2026-11-16" in said and "trading after the close" in said
    d.until(MONDAY.replace(hour=16, minute=40), start=CLOSE + timedelta(hours=1))
    assert d.held == {} and d.working == []
    assert any(x.startswith("Mon 15:50") and "(last day)" in x for x in log)
    [row] = d.rows("scores.jsonl")
    assert (row["days"], row["last"]) == (1, "2026-11-16")
    assert row["stock"] == pytest.approx(87 / row["price"] - 1, abs=0.002)


def test_at_the_open_the_stop_goes_with_the_order(tmp_path):
    d = Desk(tmp_path, [(FRIDAY, 390, 110)], says(), news=News(results(SEVEN)))
    d.until(FRIDAY.replace(hour=9, minute=40), start=FRIDAY.replace(hour=9, minute=25))
    [(kind, action, shares, _, outside)] = d.working
    assert (kind, action, outside) == ("STP", "SELL", False) and d.held == {"XYZ": shares}


def test_what_moves_later_is_looked_at_again(tmp_path):
    """Nothing at 7:00, 6% up from 8:00 on."""
    d = Desk(tmp_path, [(PRE, 240, 100), (PRE + timedelta(hours=4), 90, 106), (FRIDAY, 390, 106)], says())  # fmt: skip
    d.until(FRIDAY.replace(hour=7, minute=59))
    assert d.api.requests == []
    d.until(FRIDAY.replace(hour=8, minute=15), start=FRIDAY.replace(hour=7, minute=59))
    assert len(d.api.requests) == 1 and d.held


def test_a_wide_spread_waits(tmp_path, monkeypatch):
    real = BackendClient.quote

    async def quote(self, symbol):
        q = await real(self, symbol)
        early = now_ny() < FRIDAY.replace(hour=8, minute=0)
        return q | {"bid": 109.0, "ask": 111.0} if symbol == "XYZ" and early else q

    monkeypatch.setattr(BackendClient, "quote", quote)
    d = Desk(tmp_path, whole_day(110, 110), says())
    d.until(FRIDAY.replace(hour=7, minute=58))
    assert d.api.requests == [] and d.held == {}
    d.until(FRIDAY.replace(hour=8, minute=15), start=FRIDAY.replace(hour=7, minute=58))
    assert d.held


def test_the_evening_is_measured_from_todays_close(tmp_path):
    """Up 8% during the session, for whatever reason, and nothing after the results."""
    d = Desk(
        tmp_path, whole_day(100, 108), says(), news=News(results(CLOSE + timedelta(minutes=5)))
    )
    d.until(CLOSE + timedelta(hours=2), start=CLOSE)
    assert d.api.requests == [] and [r["not_now"] for r in d.rows("events.jsonl")] == [
        "gap of 0.0 daily ranges only"
    ]


def test_an_order_waits_for_a_better_spread(tmp_path, monkeypatch):
    real, d = BackendClient.quote, Desk(tmp_path, whole_day(110, 110), says())

    async def quote(self, symbol):
        q = await real(self, symbol)
        wide = d.api.requests and now_ny() < SEVEN + timedelta(minutes=2)
        return q | {"bid": 109.5, "ask": 110.5} if symbol == "XYZ" and wide else q

    monkeypatch.setattr(BackendClient, "quote", quote)
    seen = []

    async def look(algo):
        await until(SEVEN + timedelta(minutes=1, seconds=50))
        seen.append((len(d.api.requests), d.held))

    d.until(SEVEN + timedelta(minutes=3), meanwhile=look)
    assert seen == [(1, {})] and d.held


def test_before_the_open_the_stop_stays(tmp_path):
    prices = [(PRE, 240, 110), (PRE + timedelta(hours=4), 90, 119), (FRIDAY, 390, 119)]
    d = Desk(tmp_path, prices, says())
    d.until(SEVEN + timedelta(minutes=5))
    [before] = d.working
    d.until(FRIDAY.replace(hour=9, minute=29), start=SEVEN + timedelta(minutes=5))
    assert d.working == [before]
    d.until(FRIDAY.replace(minute=35), start=FRIDAY.replace(hour=9, minute=29))
    assert d.working[0][3] == pytest.approx(117, abs=0.2)


@pytest.mark.parametrize("answer", [says(name="stay_out"), says(chance=0.53)])
def test_no_side_or_a_weak_one_orders_nothing(tmp_path, answer):
    d = Desk(tmp_path, whole_day(110, 110), answer)
    d.until(FRIDAY.replace(hour=8))
    assert len(d.rows("forecasts.jsonl")) == 1 and d.rows("orders.jsonl") == [] and d.held == {}


def test_another_algos_stock_is_read_and_scored_but_not_traded(tmp_path, monkeypatch, log):
    monkeypatch.setattr(module, "EXCLUDE", frozenset({"XYZ"}))
    d = Desk(tmp_path, whole_day(110, 110), says())
    d.until(FRIDAY.replace(hour=16, minute=20))
    assert d.held == {} and len(d.rows("scores.jsonl")) == 1
    [order] = d.rows("orders.jsonl")
    assert (order["ok"], order["why"]) == (False, "XYZ is traded by another strategy.")


def test_there_is_no_cap_on_positions(tmp_path):
    names = [f"S{n}" for n in range(8)]
    for name in names:
        market(tmp_path, whole_day(110, 110), name)
    news = News(*[results(symbol=name) for name in names])
    d = Desk(tmp_path, whole_day(110, 110), *[says()] * 8, news=news)
    d.until(FRIDAY.replace(hour=7, minute=30))
    assert set(d.held) == set(names) and len(d.working) == 8


def test_an_order_that_does_not_fill_is_sent_again_for_five_minutes(tmp_path, monkeypatch, log):
    """Then no more. Every miss leaves nothing behind."""
    sent = []

    async def nothing(self, symbol, action, shares, limit, **flags):
        sent.append((now_ny(), flags))
        return {"orderId": len(sent), "filled": 0}

    monkeypatch.setattr(BackendClient, "fill_limit", nothing)
    d = Desk(tmp_path, whole_day(110, 110), says())
    d.until(FRIDAY.replace(hour=8))
    assert len(sent) > 5 and timedelta(minutes=4) < sent[-1][0] - sent[0][0] <= timedelta(minutes=5)
    assert sent[0][1] == {"outside_rth": True, "tif": "DAY", "exchange": "SMART"}
    [order] = d.rows("orders.jsonl")
    assert not order["ok"] and "didn't fill" in order["why"] and d.working == []


def test_a_short_under_the_restriction_rests_above_the_bid(tmp_path, monkeypatch):
    """Down 10%, SEC Rule 201 forbids selling at the bid. Unknown counts as restricted."""
    sent, bids = [], []
    real = BackendClient.enter_with_stop

    async def restricted(self, symbol):
        return None

    async def enter(self, symbol, action, shares, limit, stop, **more):
        sent.append((action, limit))
        bids.append((await self.quote(symbol))["bid"])
        return await real(self, symbol, action, shares, limit, stop, **more)

    monkeypatch.setattr(BackendClient, "ssr", restricted)
    monkeypatch.setattr(BackendClient, "enter_with_stop", enter)
    d = Desk(tmp_path, [(FRIDAY, 390, 88)], says("down"))
    d.until(FRIDAY.replace(hour=9, minute=45), start=FRIDAY)
    assert sent and all(a == "SELL" and limit > bid for (a, limit), bid in zip(sent, bids, strict=True))  # fmt: skip


def test_a_stop_ib_does_not_work_is_watched_before_the_open(tmp_path, log):
    """The price jumps over the stop-limit's limit: the process closes the position itself."""
    prices = [(PRE, 240, 110), (PRE + timedelta(hours=4), 90, 95), (FRIDAY, 390, 95)]
    d = Desk(tmp_path, prices, says())

    async def dead(algo):
        await until(FRIDAY.replace(hour=7, minute=30))
        for order in d.backend.broker.live.values():
            order.stop = 1.0  # it never fires

    d.until(FRIDAY.replace(hour=8, minute=5), meanwhile=dead)
    assert d.held == {}
    assert any("Fri 08:0" in x and "(its stop didn't fire)" in x for x in log)


def test_no_stop_no_position(tmp_path, monkeypatch, log):
    async def none(self, *args, **more):
        return None

    monkeypatch.setattr(BackendClient, "place_stop", none)
    d = Desk(tmp_path, whole_day(110, 110), says())
    d.until(FRIDAY.replace(hour=7, minute=30))
    assert d.held == {} and any("entry error" in x for x in log)


def test_a_restart_goes_on_watching_and_does_not_order_again(tmp_path, log):
    d = Desk(tmp_path, whole_day(110, 111), says())
    d.until(FRIDAY.replace(hour=7, minute=5))
    held, working = d.held, d.working
    d.until(FRIDAY.replace(hour=9), start=FRIDAY.replace(hour=7, minute=5))
    assert d.held == held and d.working == working and len(d.api.requests) == 1


def test_without_claude_it_looks_after_what_it_holds(tmp_path, monkeypatch, log):
    d = Desk(tmp_path, whole_day(110, 111), says())
    d.until(FRIDAY.replace(hour=7, minute=5))

    async def problem(self, models):
        return "no Claude API access"

    monkeypatch.setattr(Claude, "problem", problem)
    d.until(FRIDAY.replace(hour=16), start=FRIDAY.replace(hour=7, minute=6))
    assert d.held == {} and any("Only watching XYZ" in x for x in log)
    log.clear()
    d.until(FRIDAY.replace(hour=16, minute=10), start=FRIDAY.replace(hour=16))
    assert [x[13:] for x in log] == ["not started: no Claude API access"]


def test_without_a_name_for_the_sec_it_does_not_start(tmp_path, monkeypatch, log):
    d = Desk(tmp_path, whole_day(110, 111))
    d.news = None
    d.until(FRIDAY.replace(hour=7, minute=5))
    assert [x[13:] for x in log] == ["not started: SEC_USER_AGENT isn't set"]


def test_a_live_account_has_no_limits_so_nothing_starts(tmp_path, monkeypatch, log):
    d = Desk(tmp_path, whole_day(110, 111), mode="live_trading")
    d.until(FRIDAY.replace(hour=7, minute=30))
    assert d.held == {} and d.api.requests == []
    assert "there are no limits for a live_trading account" in log[0]


def test_stop_and_flatten_before_the_open(tmp_path):
    d = Desk(tmp_path, whole_day(110, 111), says())

    async def flatten(algo):
        await flatten_until_flat(algo, module.log)

    d.until(FRIDAY.replace(hour=7, minute=20), ending=flatten)
    assert d.held == {} and d.working == []


@pytest.mark.parametrize("traded", [True, False])
def test_the_dashboards_card_says_what_became_of_the_order(tmp_path, monkeypatch, traded):
    from app.services.algos import agent_service

    monkeypatch.setattr(module, "EXCLUDE", frozenset() if traded else frozenset({"XYZ"}))
    d = Desk(tmp_path, whole_day(110, 110), says())
    d.until(FRIDAY.replace(hour=8))
    monkeypatch.setattr(agent_service, "JOURNAL", tmp_path / "journal")
    [row] = agent_service.decisions()["rows"]
    assert row["said"] == "called"
    if traded:
        assert row["result"]["shares"] == d.held["XYZ"] and row["refused"] == []
    else:
        assert row["refused"] == ["XYZ is traded by another strategy."]
        assert "shares" not in row["result"]


# ---- the trailing stop


@pytest.mark.parametrize("side", [1, -1])
def test_far_ahead_the_stop_follows(tmp_path, side):
    """Range 2: nothing below +6, then 2 behind the best price, in steps of half a dollar or more."""
    algo, moved = module.ReleaseReader(Claude(Journal(tmp_path), client=Api().client), News()), []
    holding = Holding("XYZ", side, 9, 100.0, 100 - side * 6, 1, "", "", "e", "", day_range=2.0)

    class Account:
        async def tighten(self, symbol, level):
            moved.append(level)
            holding.stop = level

    algo.account = Account()

    async def go():
        for ahead in (5.9, 6.0, 6.4, 6.5, 3.0, 9.0):
            await algo.manage(holding, 100 + side * ahead)

    asyncio.run(go())
    assert moved == [100 + side * x for x in (4.0, 4.5, 7.0)]


def test_in_the_process_too(tmp_path):
    """Bought at 110, 118 from 11:00 on, 113 from 13:00 on: sold near 116, long before the close."""
    prices = [(FRIDAY, 90, 110), (FRIDAY + timedelta(minutes=90), 120, 118), (FRIDAY + timedelta(minutes=210), 180, 113)]  # fmt: skip
    d = Desk(tmp_path, prices, says())
    d.until(FRIDAY.replace(hour=12, minute=30), start=FRIDAY)
    [(_, _, _, stop, _)] = d.working
    assert stop == pytest.approx(116, abs=0.2)
    d.until(FRIDAY.replace(hour=13, minute=30), start=FRIDAY.replace(hour=12, minute=30))
    assert d.held == {}


# ---- hours and limits


@pytest.mark.parametrize(
    ("clock", "enters", "reads"),
    [
        ("04:04", False, False), ("04:06", True, False), ("05:59", True, False), ("06:00", True, True),
        ("09:19", True, True), ("09:21", False, False), ("09:34", False, False), ("09:35", True, True),
        ("10:59", True, True), ("11:00", True, False), ("15:46", False, False), ("16:04", False, False),
        ("16:05", True, True), ("19:49", True, True), ("19:51", False, False), ("21:00", False, False),
    ],
)  # fmt: skip
def test_the_hours_of_a_day(clock, enters, reads):
    now = FRIDAY.replace(hour=int(clock[:2]), minute=int(clock[3:]))
    assert (may_enter(now, True), module.reading(now)) == (enters, reads)
    saturday = now + timedelta(days=1)
    assert not may_enter(saturday, True) and not module.reading(saturday)


def test_only_an_account_that_may_trades_outside_the_session():
    """The Agent Desk keeps to the regular session."""
    early = FRIDAY.replace(hour=7)
    assert not may_enter(early, False)
    assert not config.TRADE_LIMITS["paper_trading"].extended
    limits = config.RELEASE_LIMITS["paper_trading"]
    assert set(config.RELEASE_LIMITS) == {"paper_trading"}
    assert (limits.positions, limits.entries_per_day, limits.position_usd) == (None, None, 1000)


def test_the_card_starts_it_on_paper_with_the_other_algos_stocks_excluded():
    from app.core.orders.order_tags import algo_ref, paper_only
    from app.services.algos.algo_service import ALGOS, PAPER_EXCLUDE

    entry = next(a for a in ALGOS if a["key"] == module.KEY)
    assert paper_only(algo_ref(entry["key"])) and entry.get("trades", True)
    assert (
        entry["run_env"] == {"AGENT_EXCLUDE": PAPER_EXCLUDE} and "up to $1 a day" in entry["costs"]
    )


def test_a_stop_that_cant_be_moved_just_now_is_said_once_and_stays(tmp_path, log):
    algo = module.ReleaseReader(Claude(Journal(tmp_path), client=Api().client), News())
    holding = Holding("XYZ", 1, 9, 100.0, 94.0, 1, "", "", "e", "", day_range=2.0)

    class Account:
        async def tighten(self, symbol, level):
            raise module.Refused("There is no current price for XYZ")

    algo.account = Account()

    async def go():
        for _ in range(3):
            await algo.manage(holding, 109.0)

    asyncio.run(go())
    assert holding.stop == 94.0
    assert len([x for x in log if "[XYZ] stop not moved: There is no current price" in x]) == 1
