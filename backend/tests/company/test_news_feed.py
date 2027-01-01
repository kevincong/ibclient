"""One stream of new news from every source (core/company/news_feed.py, services/company/news_feed_service.py)."""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

from app.core.company import news_feed
from app.core.market_calendar import NY
from app.services.company import news_feed_service as module
from tests.conftest import api_request

NOW = datetime(2026, 12, 29, 11, 0, tzinfo=NY)


def row(minutes_ago, title, article="a1", provider="DJ-N"):
    at = (NOW - timedelta(minutes=minutes_ago)).isoformat()
    return {"time": at, "providerCode": provider, "articleId": article, "headline": title}


def test_only_new_headlines_join_once_in_order_with_retellings_marked(monkeypatch):
    monkeypatch.setattr(module, "now_ny", lambda: NOW)
    monkeypatch.setattr(news_feed, "now_ny", lambda: NOW)
    service = module.NewsFeedService()
    rows = [
        row(1, "Press Release: Acme announces record results a -2-", "a3"),
        row(2, "Press Release: Acme announces record results", "a2"),
        row(3, "Acme names a new chief", "a1"),
        row(90, "Acme last quarter", "a0"),  # old: not new news
    ]
    service.note_headlines("ACME", rows)
    service.note_headlines("ACME", rows)  # read again: nothing twice
    items = news_feed.feed.after(0)
    assert [(i["id"], i["same_as"]) for i in items] == [("a1", None), ("a2", None), ("a3", 2)]
    assert [i["seq"] for i in news_feed.feed.after(1)] == [2, 3]
    assert [i for i in news_feed.feed.after(0) if i["symbol"] == "OTHER"] == []
    saved = [json.loads(x) for f in news_feed.DIR.iterdir() for x in f.read_text().splitlines()]
    assert [i["id"] for i in saved] == ["a1", "a2", "a3"]


def test_sec_filings_join_and_the_first_look_is_marked_as_backlog(monkeypatch):
    monkeypatch.setattr(module, "now_ny", lambda: NOW)
    asked = []

    def filing(n, at):
        event = NS(id=f"acc{n}", symbol="ACME", time=at, source="SEC 8-K", title="ACME: results")
        return NS(event=event)

    class Edgar:
        def __init__(self):
            self.listed = [filing(1, NOW - timedelta(minutes=30))]

        async def filings(self, since):
            asked.append(since)
            return self.listed

    service, edgar = module.NewsFeedService(), Edgar()
    assert asyncio.run(service.poll_sec(edgar)) == 1
    edgar.listed = [*edgar.listed, filing(2, NOW)]
    assert asyncio.run(service.poll_sec(edgar)) == 1  # the first one again isn't new
    assert asked == [NOW - module.SEC_FIRST, NOW - module.SEC_OVERLAP]
    assert [i["backlog"] for i in news_feed.feed.after(0)] == [True, False]


def test_headlines_are_scored_once_and_filings_are_not(monkeypatch):
    monkeypatch.setattr(module, "now_ny", lambda: NOW)
    asked = []

    async def tones(headlines):
        asked.append(headlines)
        return [0.5] * len(headlines)

    monkeypatch.setattr(module.news_analysis_service, "tones", tones)
    service = module.NewsFeedService()
    service.note_headlines("ACME", [row(1, "Acme wins an order")])
    news_feed.feed.add("ACME", "SEC 8-K", "acc", "ACME: results", NOW)
    asyncio.run(service.score())
    asyncio.run(service.score())
    assert asked == [["Acme wins an order"]]
    assert [i["tone"] for i in news_feed.feed.after(0)] == [0.5, None]


def test_the_route_serves_what_came_after_an_item_for_the_symbols_asked():
    news_feed.feed.add("ACME", "SEC 8-K", "1", "one", NOW)
    news_feed.feed.add("BETA", "SEC 8-K", "2", "two", NOW)
    news_feed.feed.add("ACME", "SEC 8-K", "3", "three", NOW)
    data = api_request("GET", "/news/feed?since=1&symbols=acme").json()["data"]
    assert [i["id"] for i in data["items"]] == ["3"] and data["seq"] == 3
    assert data["sec"]["on"] is False


def test_a_restart_keeps_the_items_and_the_numbering():
    first = news_feed.NewsFeed()
    first.add("ACME", "DJ-N", "1", "Acme wins an order", NOW)
    first.add("ACME", "DJ-N", "2", "Acme names a chief", NOW)
    with open(next(news_feed.DIR.iterdir()), "a") as f:
        f.write('{"seq": 3, "sym')  # cut off by a crash
    second = news_feed.NewsFeed()
    assert second.restore() == 2 and second.seq == 2
    assert second.add("ACME", "DJ-N", "1", "Acme wins an order", NOW) is None  # known
    assert second.add("ACME", "DJ-N", "3", "Acme buys a rival", NOW)["seq"] == 3


def test_watched_stocks_are_read_when_due_and_dropped_when_nobody_asks(monkeypatch):
    at = [1000.0]
    monkeypatch.setattr(module.clock, "monotonic", lambda: at[0])
    read = []

    async def headlines(symbol, total_results):
        read.append(symbol)
        service.note_headlines(symbol, [])

    service = module.NewsFeedService()
    service.watch({"BETA", "ACME"})
    asyncio.run(service.read_watched(headlines))
    asyncio.run(service.read_watched(headlines))  # not due yet
    assert read == ["ACME", "BETA"]
    at[0] += module.IB_EVERY_S
    service.note_headlines(
        "ACME", []
    )  # someone else just read it: ours would cost a request for nothing
    asyncio.run(service.read_watched(headlines))
    assert read == ["ACME", "BETA", "BETA"]
    at[0] += module.WATCH_S
    asyncio.run(service.read_watched(headlines))
    assert len(read) == 3 and service.health()["ib"]["watched"] == 0


def test_a_source_failing_for_a_while_is_reported_until_it_answers(monkeypatch):
    at = [1000.0]
    monkeypatch.setattr(module.clock, "monotonic", lambda: at[0])
    fails = [True]

    async def headlines(symbol, total_results):
        if fails[0]:
            raise RuntimeError("no connection")

    service = module.NewsFeedService()

    def round_():
        service.watch({"ACME"})
        asyncio.run(service.read_watched(headlines))

    round_()
    assert service.health()["down"] == {}  # one failure is nothing to report
    at[0] += module.DOWN_S
    round_()
    assert service.health()["down"] == {"IB": module.DOWN_S}
    assert "no connection" in service.health()["ib"]["error"]
    fails[0] = False
    at[0] += module.IB_EVERY_S
    round_()
    assert service.health()["down"] == {} and service.health()["ib"]["error"] is None


def test_the_notifier_and_preflight_report_a_source_that_is_down(monkeypatch):
    import sys
    from pathlib import Path

    from tools import discord_notifier

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    import preflight

    health = {
        "ib_connected": True,
        "news_feed": {"sec": {"on": True, "error": "ConnectTimeout"}, "down": {"SEC": 420}},
    }
    alerts = discord_notifier.health_alerts(health, NOW)
    assert alerts["news_sec"] == "🟠 News feed: SEC not read for 7 min (ConnectTimeout)"
    lines = [x for x in preflight.check_health(health) if "news feed" in x[1]]
    assert lines == [(preflight.WARN, "news feed: SEC not read for 7 min")]
    health["news_feed"] = {"sec": {"on": True}, "down": {}}
    assert "news_sec" not in discord_notifier.health_alerts(health, NOW)
    assert next(x for x in preflight.check_health(health) if "news feed" in x[1])[0] == preflight.OK


def test_a_headline_is_held_back_until_scored_and_the_score_survives_a_restart(monkeypatch):
    clock_ = [NOW]
    monkeypatch.setattr(news_feed, "now_ny", lambda: clock_[0])
    first = news_feed.NewsFeed()
    item = first.add("ACME", "DJ-N", "1", "Acme wins an order", NOW)
    first.add("ACME", "SEC 8-K", "2", "ACME: results", NOW)
    assert first.since() == ([], 0, 0)  # the cursor doesn't move past it
    first.scored(item, 0.7)
    assert [i["tone"] for i in first.since()[0]] == [0.7, None]
    second = news_feed.NewsFeed()
    second.restore()
    assert second.after(0)[0]["tone"] == 0.7
    unscored = second.add("ACME", "DJ-N", "3", "Acme names a chief", NOW)
    assert second.since(2) == ([], 2, 0)
    clock_[0] += news_feed.SCORE_WAIT  # no model: not held for ever
    assert second.since(2) == ([unscored], 3, 0)
    assert second.since(0, limit=1) == ([unscored], 3, 2)  # and what a small limit cut is said


def test_bad_lines_are_skipped_and_a_cut_line_does_not_cost_the_next_item():
    news_feed.DIR.mkdir(parents=True)
    path = news_feed.DIR / "2026-12-29.jsonl"
    path.write_text('null\n[1]\n{"seq": 9, "tone": 1}\n{"title": "x"}\n{"seq": 3, "sym')
    feed_ = news_feed.NewsFeed()
    assert feed_.restore() == 0
    feed_.add("ACME", "DJ-N", "1", "Acme wins an order", NOW)
    assert news_feed.NewsFeed().restore() == 1


def test_opposite_news_is_not_a_retelling():
    feed_ = news_feed.NewsFeed()
    feed_.add("ACME", "DJ-N", "1", "FDA approves Acme drug for adults with rare disease", NOW)
    other = feed_.add(
        "ACME", "DJ-N", "2", "FDA rejects Acme drug for adults with rare disease", NOW
    )
    assert other["same_as"] is None


def test_a_hung_source_is_reported_after_five_minutes_however_long_a_round_takes(monkeypatch):
    at = [1000.0]
    monkeypatch.setattr(module.clock, "monotonic", lambda: at[0])
    asked = []

    async def hung(symbol, total_results):
        asked.append(symbol)
        at[0] += 15  # the request's timeout
        raise TimeoutError

    service = module.NewsFeedService()
    service.watch({f"S{n}" for n in range(100)} | {"not a symbol!"})
    asyncio.run(service.read_watched(hung))
    assert len(asked) == module.GIVE_UP and service.health()["ib"]["watched"] == 100
    at[0] = 1000.0 + module.DOWN_S
    assert service.health()["down"] == {"IB": module.DOWN_S}


def test_an_unknown_stock_is_dropped_not_counted_as_a_failure():
    async def read(symbol, total_results):
        raise module.NotFoundError("no such stock")

    service = module.NewsFeedService()
    service.watch({"NOPE"})
    asyncio.run(service.read_watched(read))
    assert service.health()["ib"]["watched"] == 0 and service.health()["down"] == {}
