"""Recorded scans in the backtester: ``SimScans`` / ``/watchlist/scan/{code}``
and ``fetch --scans`` (no IB)."""

import asyncio
import json
from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest
from backtest.__main__ import fetch_scans
from backtest.bars import DataStore
from backtest.recordings import scans
from backtest.sim.broker import SimBroker
from backtest.sim.server import SimBackend
from backtest.sim.synth import MarketSim, SimParams

from app.core import clock
from app.core.market_calendar import NY

DAY = date(2026, 11, 24)
CODE = "SCAN_stVolumeVsAvg5min_DESC"


def at(hhmm: str, second: int = 0, day: date = DAY) -> float:
    h, m = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m, second, tzinfo=NY).timestamp()


def snapshot(folder, slot: str, ts: float, symbols: list[str], code: str = CODE, day=DAY):
    stamp = {"ts": ts, "ny": "", "slot": slot}
    rows = [{**stamp, "rank": i, "symbol": s} for i, s in enumerate(symbols)]
    scans.append(str(folder), day, code, rows or [{**stamp, "rank": -1, "symbol": ""}])


def test_serves_the_latest_snapshot_known_by_then(tmp_path):
    snapshot(tmp_path, "09:30", at("09:30", 21), ["AAA", "BBB", "CCC"])
    snapshot(tmp_path, "09:35", at("09:35", 18), ["CCC", "AAA"])
    snapshot(tmp_path, "09:40", at("09:40", 19), [])  # scanned, nothing matched
    sim = scans.SimScans(str(tmp_path))
    with pytest.raises(scans.ScanNotRecorded):
        sim.scan(CODE, at("09:30", 20))  # the 09:30 answer arrived at :21
    assert sim.scan(CODE, at("09:30", 21)) == ["AAA", "BBB", "CCC"]
    assert sim.scan(CODE, at("09:35", 17), limit=2) == ["AAA", "BBB"]  # by recording time, not slot
    assert sim.scan(CODE, at("09:39")) == ["CCC", "AAA"]
    assert sim.scan(CODE, at("15:00")) == []  # the last snapshot was empty: a real empty answer
    with pytest.raises(scans.ScanNotRecorded):
        sim.scan(CODE, at("10:00", day=date(2026, 11, 25)))  # another day: not yesterday's list
    with pytest.raises(scans.ScanNotRecorded):
        sim.scan("HIGH_OPEN_GAP", at("10:00"))  # never recorded


def test_simulated_backend_route(tmp_path, monkeypatch):
    snapshot(tmp_path / "scans", "09:30", at("09:30", 21), ["AAA", "BBB"])
    params = SimParams()
    market = MarketSim(DataStore(str(tmp_path / "bars")), params)
    backend = SimBackend(
        market, SimBroker(market, params), scans=scans.SimScans(str(tmp_path / "scans"))
    )
    http = backend.client()

    def get(now: float, code: str = CODE):
        monkeypatch.setattr(clock, "time", lambda: now)
        return asyncio.run(http.get(f"/watchlist/scan/{code}", params={"limit": 1}))

    early, ok = get(at("09:30", 5)), get(at("09:31"))
    assert early.status_code == 404 and "no recorded snapshot" in early.json()["detail"]
    assert ok.status_code == 200 and ok.json()["data"]["symbols"] == ["AAA"]


def test_fetch_scans_pulls_each_days_names_ending_that_day(tmp_path):
    folder = tmp_path / "scans"
    snapshot(folder, "09:30", at("09:30"), ["AAA", "BBB"])
    snapshot(folder, "09:31", at("09:31"), ["BBB"], code="HIGH_OPEN_GAP")
    friday = date(2026, 11, 20)
    snapshot(folder, "09:30", at("09:30", day=friday), ["AAA", "CCC"], day=friday)
    asked: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = dict(request.url.params)
        asked.append((request.url.path, query))
        if "/history/" in request.url.path:
            day = query.get("end", "2026-11-24")
            stamp = f"{day}T09:30:00-05:00" if query["bar_size"] == "1 min" else day
            bar = {"date": stamp, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
            return httpx.Response(200, json={"success": True, "data": [bar]})
        return httpx.Response(200, json={"success": True, "data": {"stockType": "COMMON"}})

    args = SimpleNamespace(
        data=str(tmp_path / "bars"),
        scans_dir=str(folder),
        backend="http://x",
        days=None,
        ext=False,
        daily="1 Y",
        adjusted=False,
        quotes=False,
        update=False,
        scan_codes=None,
    )
    fetch_scans(args, ["2026-11-20", "2026-11-24", "2026-11-23"], httpx.MockTransport(handler))

    minute = [(p.split("/")[-1], q["end"]) for p, q in asked if q.get("bar_size") == "1 min"]
    assert minute == [
        ("AAA", "2026-11-20"),
        ("CCC", "2026-11-20"),
        ("BBB", "2026-11-24"),
        ("AAA", "2026-11-24"),
    ]
    assert all(
        q["duration"] == "5 D" for p, q in asked if q.get("bar_size") == "1 min"
    )  # one request
    daily = [p.split("/")[-1] for p, q in asked if q.get("bar_size") == "1 day"]
    assert daily == ["AAA", "CCC", "BBB"]  # once per name
    contracts = json.loads((tmp_path / "bars" / "contracts.json").read_text())
    assert set(contracts) == {"AAA", "BBB", "CCC"}


# --- top trade rate's recorded screener ---


def _top_trade_rate(tmp_path, monkeypatch, recordings, bars=("AAA", "BBB", "CCC")):
    store = DataStore(str(tmp_path / "bars"))
    for i, symbol in enumerate(bars):  # CCC trades most: the stand-in would list it first
        rows = [
            {"date": f"2026-11-24 {m // 60:02d}:{m % 60:02d}:00-05:00", "open": 10, "high": 10.1,
             "low": 9.9, "close": 10, "volume": 1000 * (i + 1)}
            for m in range(570, 660)
        ]  # fmt: skip
        store.save(symbol, rows)
    for slot, second, symbols in recordings:
        snapshot(tmp_path / "scans", slot, at(slot, second), symbols, code="TOP_TRADE_RATE")
    market = MarketSim(store, SimParams())
    backend = SimBackend(
        market, SimBroker(market, SimParams()), scans=scans.SimScans(str(tmp_path / "scans"))
    )
    http = backend.client()

    def get(now: float, limit: int = 20, name: str = "top-trade-rate"):
        monkeypatch.setattr(clock, "time", lambda: now)
        r = asyncio.run(http.get(f"/watchlist/{name}", params={"limit": limit}))
        assert r.status_code == 200
        return r.json()["data"]["symbols"]

    return backend, get


def test_top_trade_rate_follows_the_recording_minute_by_minute(tmp_path, monkeypatch):
    backend, get = _top_trade_rate(
        tmp_path,
        monkeypatch,
        [("09:31", 5, ["BBB", "NOBARS", "AAA"]), ("09:32", 6, ["AAA"]), ("09:33", 4, [])],
    )
    assert get(at("09:31", 4)) == []  # nothing known yet: not the stand-in's list
    assert get(at("09:31", 5)) == ["BBB", "AAA"]  # real order; a name without bars is left out
    assert get(at("09:31", 30), limit=2) == ["BBB"]  # IB's top 2, then those with bars
    assert get(at("09:32", 6)) == ["AAA"]
    assert get(at("09:33", 10)) == []  # the scan answered with nothing
    assert get(at("09:36")) == []  # 2.9 min without a list: a gap, never an old list
    assert backend.screener == {"recorded": 6, "gaps": 3, "listed": 6, "priced": 4, "fixed": 0}
    assert "CCC" in get(at("09:36"), name="most-active")  # only this scan is recorded


def test_a_list_goes_stale_after_the_limit(tmp_path, monkeypatch):
    _, get = _top_trade_rate(tmp_path, monkeypatch, [("09:40", 0, ["AAA"])])
    assert get(at("09:40") + scans.TOP_TRADE_RATE_MAX_AGE) == ["AAA"]
    assert get(at("09:40") + scans.TOP_TRADE_RATE_MAX_AGE + 1) == []


def test_a_day_without_a_recording_uses_the_fixed_names_and_says_so(tmp_path, monkeypatch):
    backend, get = _top_trade_rate(tmp_path, monkeypatch, [])
    assert get(at("09:45")) == ["CCC", "BBB", "AAA"]
    assert backend.screener["fixed"] == 1 and backend.screener["recorded"] == 0
    from backtest.sim import report

    empty = report.summarize([], [])
    assert "not the real screener" in report.format_summary(empty | {"screener": backend.screener})
    seen = {"recorded": 5, "gaps": 1, "listed": 40, "priced": 38, "fixed": 0}
    text = report.format_summary(empty | {"screener": seen})
    assert "38 of 40 names had bars" in text and "WARNING" not in text


def test_the_recorder_asks_for_the_list_as_the_algo_does():
    from tools import scan_recorder

    job = next(j for j in scans.JOBS if j.name == "TOP_TRADE_RATE")
    # no tradable filter; 50 rows, of which the algo reads the top 20
    assert scan_recorder.query(job) == {"location": "STK.US", "limit": 50}
    slots = job.slots(DAY)
    assert len(slots) == 390 and slots[0].strftime("%H:%M") == "09:30"


def test_symbols_of_chosen_scans_only(tmp_path):
    snapshot(tmp_path, "09:30", at("09:30"), ["AAA"], code="TOP_TRADE_RATE")
    snapshot(tmp_path, "09:31", at("09:31"), ["BBB"], code="HIGH_OPEN_GAP")
    assert set(scans.symbols_on(str(tmp_path), DAY)) == {"AAA", "BBB"}
    assert scans.symbols_on(str(tmp_path), DAY, ["HIGH_OPEN_GAP"]) == ["BBB"]
