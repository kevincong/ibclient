"""The news archive (``backtest/sources/news.py``) against a fake of IB's paging:
``start`` is an exclusive "before" cursor, 300 per page, minute-resolution
UTC times, newest first."""

import json
from datetime import UTC, datetime, time, timedelta

import httpx
from backtest.sources import news

from app.services.company.news_service import _utc

T0 = datetime(2026, 6, 1, 13, 30, tzinfo=UTC)


class FakeIB:
    def __init__(self, items):
        self.items = items  # dicts with aware "dt"
        self.calls = 0
        self.fail_at = None

    def add(self, n, minutes_from, prefix, per_minute=3):
        for i in range(n):
            dt = T0 + timedelta(minutes=minutes_from + i // per_minute)
            self.items.append({"dt": dt, "articleId": f"{prefix}{i}"})

    def get(self, path, total_results=300, start="", provider_codes=""):
        self.calls += 1
        if self.fail_at == self.calls:
            return None, "IB timeout"
        before = (
            datetime.strptime(start, "%Y-%m-%d %H:%M:%S.0").replace(tzinfo=UTC) if start else None
        )
        rows = sorted(
            (h for h in self.items if before is None or h["dt"] < before),
            key=lambda h: (h["dt"], h["articleId"]),
            reverse=True,
        )[:total_results]
        return [
            {
                "time": _utc(h["dt"].replace(tzinfo=None)),
                "providerCode": "DJ-N",
                "articleId": h["articleId"],
                "headline": f"headline {h['articleId']}",
            }
            for h in rows
        ], None


def test_backend_marks_ib_headline_times_as_utc():
    assert _utc(datetime(2026, 11, 23, 23, 8)) == "2026-11-23 23:08:00+00:00"
    assert news.parse_time("2026-11-23 23:08:00") == datetime(2026, 11, 23, 23, 8, tzinfo=UTC)
    assert news.cursor(datetime(2026, 11, 23, 23, 8, tzinfo=UTC)) == "2026-11-23 23:09:00.0"


def test_pages_back_to_the_start_without_losing_a_minute_split_by_a_page(tmp_path):
    ib = FakeIB([])
    ib.add(1000, 0, "a", per_minute=7)  # 300 isn't a multiple of 7: every page ends mid-minute
    added, total = news.archive(ib.get, str(tmp_path), "AAPL", say=lambda _: None)
    rows = news.load(str(tmp_path), "AAPL")
    assert added == total == len(ib.items) == len(rows)
    assert len({r["articleId"] for r in rows}) == len(rows)
    times = [news.parse_time(r["time"]) for r in rows]
    assert times == sorted(times) and rows[0]["time"] == "2026-06-01 13:30:00+00:00"


def test_a_later_run_fetches_only_the_new_headlines(tmp_path):
    ib = FakeIB([])
    ib.add(900, 0, "a")
    news.archive(ib.get, str(tmp_path), "AAPL", say=lambda _: None)
    ib.add(10, 5000, "new")
    ib.calls = 0
    added, total = news.archive(ib.get, str(tmp_path), "AAPL", say=lambda _: None)
    assert (added, total, ib.calls) == (10, 910, 2)  # the new page, then one all-known page
    ib.calls = 0
    assert news.archive(ib.get, str(tmp_path), "AAPL", say=lambda _: None) == (0, 910)
    assert ib.calls == 1


def test_an_error_saves_nothing_so_no_gap_is_left_behind(tmp_path):
    ib = FakeIB([])
    ib.add(900, 0, "a")
    news.archive(ib.get, str(tmp_path), "AAPL", say=lambda _: None)
    ib.add(700, 5000, "new")  # three pages of new headlines
    ib.calls, ib.fail_at = 0, 2
    said = []
    assert news.archive(ib.get, str(tmp_path), "AAPL", say=said.append) == (0, 900)
    assert "nothing saved" in said[0] and len(news.load(str(tmp_path), "AAPL")) == 900
    ib.fail_at = None
    assert news.archive(ib.get, str(tmp_path), "AAPL", say=lambda _: None) == (700, 1600)


def test_fetch_news_over_http(tmp_path):
    ib = FakeIB([])
    ib.add(5, 0, "a")

    def handler(request):
        params = dict(request.url.params)
        data, _ = ib.get(request.url.path, int(params["total_results"]), params.get("start", ""))
        return httpx.Response(200, json={"success": True, "data": data})

    said = []
    news.fetch_news(
        "http://x", str(tmp_path), ["aapl"], say=said.append, transport=httpx.MockTransport(handler)
    )
    assert said == ["news AAPL: +5, 5 headlines 2026-06-01..2026-06-01"]
    first = json.loads((tmp_path / "AAPL.jsonl").read_text().splitlines()[0])
    assert first == {
        "time": "2026-06-01 13:30:00+00:00",
        "providerCode": "DJ-N",
        "articleId": "a0",
        "headline": "headline a0",
    }


def _archive(folder, symbol, rows):
    news.save(str(folder), symbol, [_row(*r) for r in rows])


def _row(article_id, when, text="headline", provider="DJ-N"):
    return {
        "time": when.astimezone(UTC).isoformat(sep=" "),
        "providerCode": provider,
        "articleId": article_id,
        "headline": text,
    }


def test_sim_news_serves_a_headline_only_after_its_delay(tmp_path):
    _archive(
        tmp_path,
        "AAPL",
        [
            ("a", T0, "first", "BRFG"),
            ("b", T0 + timedelta(minutes=1), "second"),
            ("c", T0 + timedelta(minutes=2), "third"),
        ],
    )
    sim = news.SimNews(str(tmp_path), delay=60)
    at = (T0 + timedelta(minutes=2, seconds=59)).timestamp()
    assert [h["articleId"] for h in sim.headlines("aapl", at)] == ["b", "a"]  # c not yet
    assert [h["articleId"] for h in sim.headlines("AAPL", at + 1)] == ["c", "b", "a"]
    assert [h["articleId"] for h in sim.headlines("AAPL", at + 1, total=1)] == ["c"]
    assert [h["articleId"] for h in sim.headlines("AAPL", at + 1, providers="BRFG")] == ["a"]
    before = news.cursor(T0)  # T0 + 1 minute, exclusive
    assert [h["articleId"] for h in sim.headlines("AAPL", at + 1, start=before)] == ["a"]
    assert sim.headlines("MSFT", at) == []  # no archive: no news


def test_news_sentiment_backtests_on_the_archive(tmp_path):
    from backtest.bars import DataStore
    from backtest.sim import runner
    from backtest.sources import fetch

    from app.core.market_calendar import NY

    day = datetime(2026, 7, 1).date()
    store = DataStore(str(tmp_path / "bars"))
    fetch.generate(store, ["AAA"], 1, day, seed=3, say=lambda _: None)
    folder = tmp_path / "news"
    at = lambda h, m: datetime(2026, 7, 1, h, m, tzinfo=NY)  # noqa: E731
    _archive(
        folder,
        "AAA",
        [
            ("old", at(8, 0), "AAA beats estimates, raises guidance"),  # before the run: baselined
            ("new", at(11, 0), "AAA beats estimates, raises guidance, record revenue"),
            ("later", at(17, 0), "AAA beats estimates, raises guidance"),  # after the run
        ],
    )
    (label, start, end) = runner.windows(store, day, day, (time(9, 25), time(16, 5)), True)[0]
    result = runner.run_window(
        {
            "algo": "news_sentiment",
            "data_dir": store.root,
            "news_dir": str(folder),
            "label": label,
            "start": start,
            "end": end,
            "overrides": {"SYMBOLS": ["AAA"]},
        }
    )
    assert result["error"] is None
    trips = result["trades"] + result["open"]
    assert len(trips) == 1, trips
    entry = datetime.fromisoformat(trips[0]["entry_time"]).astimezone(NY)
    assert at(11, 15) <= entry < at(11, 17)  # the quick rule: 15 minutes after the headline
