"""``fetch --update`` asks IB only from the last day already held, and the store ends up with the
same bars as after the whole page (the after-close routine re-loaded 5 days of ~2,100 names, ~70 min)."""

from datetime import date, datetime, time, timedelta

import httpx
import pytest
from backtest.bars import DataStore
from backtest.sources import fetch

from app.core.market_calendar import NY, is_trading_day

END = date(2026, 12, 30)  # a night session follows it, as it does most days


def sessions(end: date, n: int) -> list[date]:
    out, day = [], end
    while len(out) < n:
        if is_trading_day(day):
            out.append(day)
        day -= timedelta(days=1)
    return out[::-1]


def bars(days: list[date], scale: float = 1.0) -> list[dict]:
    """One bar an hour per session: from 21:00 the evening before to 19:00."""
    rows = []
    for day in days:
        start = datetime.combine(day, datetime.min.time(), NY)
        for hour in (-3, *range(4, 20)):
            price = (100 + day.day + hour / 100) * scale
            stamp = str(start + timedelta(hours=hour))
            ohlc = dict.fromkeys(("open", "high", "low", "close"), price)
            rows.append({"date": stamp, **ohlc, "volume": 1000})
    return rows


class Backend:
    """IB's history for one stock. It counts sessions, which begin at 21:00 the evening before, and
    the one already begun at the end asked for (midnight) is one of them: measured 2027-01-01, "1 D"
    to 2026-12-30 is that day's 21:00 to 23:59 only, "2 D" starts on the 29th at 21:00."""

    def __init__(self, scale: float = 1.0):
        self.scale, self.asked = scale, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if "/market/history/" not in request.url.path:
            return httpx.Response(200, json={"success": True, "data": {}})
        p = request.url.params
        n = int(p["duration"].split()[0])
        self.asked.append((n, "quotes" in p))
        midnight = datetime.combine(date.fromisoformat(p["end"]) + timedelta(days=1), time(), NY)
        rows = bars(sessions(midnight.date(), n), self.scale)
        rows = [r for r in rows if datetime.fromisoformat(r["date"]) < midnight]
        return httpx.Response(200, json={"success": True, "data": rows})


def run(store: DataStore, backend: Backend, **kw) -> None:
    args = {"ext_hours": True, "quotes": True, "update": True, "end": END, "say": lambda s: None}
    args |= kw
    transport = httpx.MockTransport(backend)
    assert fetch.fetch(store, "http://b", ["AAPL"], 5, transport=transport, **args) == []


def hold(store: DataStore, rows: list[dict], kinds=("1min", "1min_bidask")) -> None:
    for kind in kinds:
        store.save("AAPL", rows, kind)


def whole_page(tmp_path, held: list[dict], scale: float = 1.0) -> DataStore:
    store = DataStore(str(tmp_path / "whole"))
    hold(store, held)
    run(store, Backend(scale), update=False)
    return store


def same(a: DataStore, b: DataStore) -> bool:
    return all(a.raw("AAPL", k) == b.raw("AAPL", k) for k in ("1min", "1min_bidask"))


def test_an_unfinished_last_day_is_asked_again_with_the_new_one(tmp_path):
    """The evening run stores a day whose after-hours session still trades."""
    held = bars(sessions(date(2026, 12, 29), 5))[:-2]  # fetched at 18:00
    store, backend = DataStore(str(tmp_path / "a")), Backend()
    hold(store, held)
    run(store, backend)
    assert same(store, whole_page(tmp_path, held))
    assert backend.asked == [(3, False), (3, True)]


@pytest.mark.parametrize(("last", "asked"), [(1, 3), (2, 4), (3, 5), (4, 5), (5, 5), (9, 5)])
def test_it_asks_back_to_the_last_day_held(tmp_path, last, asked):
    held = bars(sessions(sessions(END, last + 1)[0], 5))
    store, backend = DataStore(str(tmp_path / "a")), Backend()
    hold(store, held)
    run(store, backend)
    assert backend.asked == [(asked, False), (asked, True)]
    assert same(store, whole_page(tmp_path, held))


def test_a_second_run_the_same_day_asks_for_that_day_only(tmp_path):
    store, backend = DataStore(str(tmp_path)), Backend()
    hold(store, bars(sessions(END, 5)))
    run(store, backend)
    assert backend.asked == [(2, False), (2, True)]


def test_a_name_never_stored_gets_the_whole_page(tmp_path):
    store, backend = DataStore(str(tmp_path)), Backend()
    run(store, backend)
    assert backend.asked == [(5, False), (5, True)]


def test_a_hole_in_the_days_before_gets_the_whole_page(tmp_path):
    days = sessions(END, 5)
    store, backend = DataStore(str(tmp_path)), Backend()
    hold(store, bars([days[0], days[2], days[3]]))
    run(store, backend)
    assert backend.asked[0] == (5, False)


def test_bars_of_the_evening_before_do_not_make_a_day_held(tmp_path):
    """21:00 of the 28th belongs to the 29th's session: the 28th itself is missing."""
    days = sessions(END, 5)  # 23, 24, 28, 29, 30
    store, backend = DataStore(str(tmp_path)), Backend()
    hold(store, bars([days[0], days[1], days[3]]))
    assert any(
        datetime.fromtimestamp(b.ts, NY).date() == days[2] for b in store.raw("AAPL")
    )  # only its night
    run(store, backend)
    assert backend.asked[0] == (5, False)


@pytest.mark.parametrize(("behind", "ahead"), [("1min_bidask", "1min"), ("1min", "1min_bidask")])
def test_a_kind_that_failed_last_night_is_asked_from_where_it_stops(tmp_path, behind, ahead):
    store, backend = DataStore(str(tmp_path)), Backend()
    hold(store, bars(sessions(date(2026, 12, 29), 5)), kinds=(ahead,))
    hold(store, bars(sessions(date(2026, 12, 28), 5)), kinds=(behind,))
    run(store, backend)
    assert backend.asked == [(4, False), (4, True)]


def test_stepping_back_after_empty_answers_asks_whole_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch.time, "sleep", lambda s: None)
    store, backend = DataStore(str(tmp_path)), Backend()
    hold(store, bars(sessions(date(2026, 12, 29), 5)))
    asked = []

    def nothing_for_the_last_day(request: httpx.Request) -> httpx.Response:
        p = request.url.params
        if p.get("end") == str(END):
            asked.append(p["duration"])
            return httpx.Response(200, json={"success": True, "data": []})
        return backend(request)

    run(store, nothing_for_the_last_day)
    assert set(asked) == {"3 D"}
    assert backend.asked == [(5, False), (5, True)]


@pytest.mark.parametrize("scale", [0.5, 1 / 1.05, 1 / 1.02], ids=["2:1", "5% stock", "2% stock"])
def test_after_a_split_the_whole_page_is_loaded(tmp_path, scale):
    """IB's past bars come back on the new scale: a short update would leave days on the old one."""
    held = bars(sessions(date(2026, 12, 29), 5))
    store, backend = DataStore(str(tmp_path / "a")), Backend(scale)
    hold(store, held)
    run(store, backend)
    assert backend.asked == [(3, False), (5, False), (5, True)]
    assert same(store, whole_page(tmp_path, held, scale))


def test_without_the_flag_the_whole_page_is_loaded(tmp_path):
    store, backend = DataStore(str(tmp_path)), Backend()
    hold(store, bars(sessions(date(2026, 12, 29), 5)))
    run(store, backend, update=False)
    assert backend.asked == [(5, False), (5, True)]
