"""Recorded scans in the backtester: ``SimScans`` / ``/watchlist/scan/{code}``
and ``fetch --scans`` (no IB)."""

import asyncio
import json
from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest
from backtest import scans
from backtest.__main__ import fetch_scans
from backtest.broker import SimBroker
from backtest.data import DataStore
from backtest.server import SimBackend
from backtest.synth import MarketSim, SimParams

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
