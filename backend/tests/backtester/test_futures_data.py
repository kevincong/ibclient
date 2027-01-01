"""backtest/sources/futures_data.py: the back-adjusting stitcher, and the fetch against a fake backend."""

import asyncio
import itertools
import json
import os
from datetime import date, timedelta
from types import SimpleNamespace

import httpx
import pytest
from backtest import columnar, datasets
from backtest.sources import futures_data as fd

from app.core.ib.contracts import ContractCache
from app.core.ib.ib_connection import ib_connection
from app.core.market import futures as fut

MES = fut.MARKETS["MES"]


def _c(local, expiry, con_id):
    return fut.FutureContract(con_id, "MES", local, expiry, 5.0, 0.25, "CME", "MES")


# MESH7 rolls 2027-03-12, MESM7 2027-06-11 (5 business days before expiry)
H7, M7, U7 = (
    _c("MESH7", date(2027, 3, 19), 1),
    _c("MESM7", date(2027, 6, 18), 2),
    _c("MESU7", date(2027, 9, 17), 3),
)


def _bars(days, start, step=1.0):
    """Daily bars on ``days`` whose close climbs ``step`` a day from ``start``."""
    return {
        d.isoformat(): {
            "open": start + i * step,
            "high": start + i * step + 1,
            "low": start + i * step - 1,
            "close": start + i * step,
            "volume": 100.0,
        }
        for i, d in enumerate(days)
    }


def _weekdays(a, b):
    d, out = a, []
    while d <= b:
        if fut.is_business_day(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def test_stitch_holds_the_active_contract_and_back_adjusts_by_the_roll_gap():
    days = _weekdays(date(2027, 3, 1), date(2027, 6, 30))
    bars = {
        "MESH7": _bars(days[:15], 100.0),  # to 03-19
        "MESM7": _bars(days, 110.0),  # trades the whole time, 10 points above
        "MESU7": _bars(days, 130.0),
    }
    out = fd.stitch(MES, [H7, M7, U7], bars)
    # starts on H7's roll day: before it, which contract was held needs the one before H7
    assert out.rows[0]["date"] == "2027-03-12" and out.rows[0]["contract"] == "MESM7"
    assert {r["contract"] for r in out.rows} == {"MESM7", "MESU7"}
    (roll,) = out.rolls
    assert roll["from"] == "MESM7" and roll["to"] == "MESU7" and roll["date"] == "2027-06-11"
    assert roll["bridged"] == "2027-06-10" and roll["gap"] == pytest.approx(20.0)
    # adjusted: the series climbs 1 a day across the roll, no jump; raw closes jump by the gap
    adj = [r["adj_close"] for r in out.rows]
    assert all(b - a == pytest.approx(1.0) for a, b in itertools.pairwise(adj))
    by_day = {r["date"]: r for r in out.rows}
    assert by_day["2027-06-11"]["roll"] == 1 and by_day["2027-06-10"]["roll"] == 0
    assert by_day["2027-06-10"]["adj_close"] == by_day["2027-06-10"]["close"] + 20.0
    assert by_day["2027-06-11"]["adj_close"] == by_day["2027-06-11"]["close"]
    assert by_day["2027-06-10"]["adj_high"] - by_day["2027-06-10"]["adj_low"] == pytest.approx(2)
    assert out.missing == []


def test_a_day_the_held_contract_lacks_is_missing_and_a_roll_without_shared_days_is_flagged():
    days = _weekdays(date(2027, 3, 1), date(2027, 6, 30))
    m7 = _bars(days, 110.0)
    del m7["2027-04-01"]
    bars = {
        "MESH7": _bars(days[:15], 100.0),
        "MESM7": m7,
        "MESU7": _bars([d for d in days if d >= date(2027, 6, 11)], 130.0),  # no day before
    }
    out = fd.stitch(MES, [H7, M7, U7], bars)
    assert out.missing == ["2027-04-01"]
    (roll,) = out.rolls
    assert roll["bridged"] is None and roll["gap"] == 0.0


def test_fewer_than_two_contracts_give_no_series():
    assert fd.stitch(MES, [H7], {"MESH7": _bars([date(2027, 3, 1)], 1.0)}).rows == []


# --- fetch against a fake backend ---


def _row(c):
    return {**c.as_dict(), "held_month": True, "roll_day": None}


class Backend:
    def __init__(self, contracts, bars):
        self.contracts, self.bars, self.asked = contracts, bars, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.asked.append((request.url.path, dict(request.url.params)))
        path = request.url.path
        if path.startswith("/futures/chain/"):
            return httpx.Response(
                200, json={"success": True, "data": {"contracts": self.contracts}}
            )
        con_id = int(path.rsplit("/", 1)[1])
        bars = self.bars.get(con_id)
        if bars is None:
            return httpx.Response(504, json={"success": False, "detail": "IB timed out"})
        return httpx.Response(200, json={"success": True, "data": {"bars": bars}})


def _ib_bars(days, start):
    rows = [{"date": d, **b} for d, b in _bars(days, start).items()]
    rows.insert(0, {"date": "2026-12-01", "open": 5, "high": 5, "low": 5, "close": 5, "volume": 0})
    return rows


def test_fetch_saves_bars_drops_ibs_padding_and_stitches(tmp_path):
    days = _weekdays(date(2027, 3, 1), date(2027, 6, 30))
    backend = Backend(
        [_row(H7), _row(M7), _row(U7)],
        {1: _ib_bars(days[:15], 100.0), 2: _ib_bars(days, 110.0), 3: _ib_bars(days, 130.0)},
    )
    lines = []
    missed = fd.fetch(
        "http://x",
        ["mes", "MES"],
        str(tmp_path),
        today=date(2027, 7, 1),
        say=lines.append,
        transport=httpx.MockTransport(backend.handler),
    )
    assert missed == [] and len(lines) == 1 and "2 rolls" not in lines[0]
    assert backend.asked[0] == ("/futures/chain/MES", {"expired": "true"})
    ends = {p: q["end"] for p, q in backend.asked[1:]}
    assert ends == {
        "/futures/history/1": "2027-03-19",  # an expired contract: its bars end at its expiry
        "/futures/history/2": "2027-06-18",
        "/futures/history/3": "2027-07-01",  # a live one: to today
    }
    bars = fd.load_bars(str(tmp_path), "MES", "MESM7")
    assert "2026-12-01" not in bars and len(bars) == len(days)  # zero-volume padding dropped
    series = fd.load_continuous(str(tmp_path), "MES")
    assert series[0]["date"] == "2027-03-12" and series[-1]["contract"] == "MESU7"
    # a second run asks only the contract that hasn't expired; an expired one keeps its file
    backend.asked.clear()
    fd.fetch(
        "http://x",
        ["MES"],
        str(tmp_path),
        today=date(2027, 7, 1),
        say=lambda *_: None,
        transport=httpx.MockTransport(backend.handler),
    )
    assert [p for p, _ in backend.asked] == ["/futures/chain/MES", "/futures/history/3"]


def test_a_contract_saved_while_live_gets_its_last_bars_after_it_expires(tmp_path):
    days = _weekdays(date(2027, 3, 1), date(2027, 6, 30))
    m7 = _ib_bars([d for d in days if d <= date(2027, 6, 18)], 110.0)
    bars = {1: _ib_bars(days[:15], 100.0), 2: m7[:20], 3: _ib_bars(days, 130.0)}
    backend = Backend([_row(H7), _row(M7), _row(U7)], bars)
    kw = dict(say=lambda *_: None, transport=httpx.MockTransport(backend.handler))
    fd.fetch("http://x", ["MES"], str(tmp_path), today=date(2027, 3, 29), **kw)
    early = fd.load_bars(str(tmp_path), "MES", "MESM7")
    bars[2] = m7[30:]  # after expiry IB serves a span that starts later than the first one
    backend.asked.clear()
    fd.fetch("http://x", ["MES"], str(tmp_path), today=date(2027, 7, 1), **kw)
    assert "/futures/history/2" in [p for p, _ in backend.asked]
    final = fd.load_bars(str(tmp_path), "MES", "MESM7")
    assert max(final) == "2027-06-17"  # 06-18 is a holiday
    assert set(early) <= set(final)
    backend.asked.clear()
    fd.fetch("http://x", ["MES"], str(tmp_path), today=date(2027, 7, 1), **kw)
    assert "/futures/history/2" not in [p for p, _ in backend.asked]  # final now


def test_fetch_keeps_contracts_ib_stopped_listing(tmp_path):
    days = _weekdays(date(2027, 3, 1), date(2027, 6, 30))
    bars = {1: _ib_bars(days[:15], 100.0), 2: _ib_bars(days, 110.0), 3: _ib_bars(days, 130.0)}
    first = Backend([_row(H7), _row(M7), _row(U7)], bars)
    kw = dict(today=date(2027, 7, 1), say=lambda *_: None)
    fd.fetch("http://x", ["MES"], str(tmp_path), transport=httpx.MockTransport(first.handler), **kw)
    later = Backend([_row(U7)], bars)  # IB no longer lists H7 and M7
    fd.fetch("http://x", ["MES"], str(tmp_path), transport=httpx.MockTransport(later.handler), **kw)
    with open(os.path.join(tmp_path, "MES", "contracts.json")) as f:
        assert sorted(json.load(f)) == ["MESH7", "MESM7", "MESU7"]
    assert [c.local_symbol for c in fd.load_contracts(str(tmp_path), "MES")] == [
        "MESH7",
        "MESM7",
        "MESU7",
    ]


def test_fetch_reports_what_it_could_not_get(tmp_path):
    days = _weekdays(date(2027, 3, 1), date(2027, 6, 30))
    backend = Backend([_row(H7), _row(M7), _row(U7)], {1: _ib_bars(days[:15], 100.0)})
    missed = fd.fetch(
        "http://x",
        ["MES", "NOPE"],
        str(tmp_path),
        today=date(2027, 7, 1),
        say=lambda *_: None,
        transport=httpx.MockTransport(backend.handler),
    )
    assert "NOPE: not a known futures market" in missed
    assert "MES MESM7: history: IB timed out" in missed and len(missed) == 3

    def down(request):
        return httpx.Response(503, json={"success": False, "detail": "not connected"})

    missed = fd.fetch(
        "http://x", ["MES"], str(tmp_path), say=lambda *_: None, transport=httpx.MockTransport(down)
    )
    assert missed == ["MES: chain: not connected"]


def test_fetch_flags_a_roll_it_could_not_bridge(tmp_path):
    days = _weekdays(date(2027, 3, 1), date(2027, 6, 30))
    late = [d for d in days if d >= date(2027, 6, 11)]
    backend = Backend(
        [_row(H7), _row(M7), _row(U7)],
        {1: _ib_bars(days[:15], 100.0), 2: _ib_bars(days, 110.0), 3: _ib_bars(late, 130.0)},
    )
    missed = fd.fetch(
        "http://x",
        ["MES"],
        str(tmp_path),
        today=date(2027, 7, 1),
        say=lambda *_: None,
        transport=httpx.MockTransport(backend.handler),
    )
    assert missed == ["MES: roll MESM7 -> MESU7 on 2027-06-11: no shared day"]


def test_the_futures_folder_is_backed_up_market_data():
    entry = datasets.classify("backtest/data/futures")
    assert entry is not None and entry.tier == "market"
    assert not columnar.is_recording(os.path.join(columnar.BACKEND, "backtest/data/futures/MES"))


# --- the backend's expired chain and history end ---


def test_the_expired_chain_asks_ib_with_include_expired_and_is_cached_apart(monkeypatch):
    asked = []

    class IB:
        async def reqContractDetailsAsync(self, contract):
            asked.append(contract.includeExpired)
            from ib_async import Future

            c = Future("MES", "20270319", "CME", multiplier="5", localSymbol="MESH7", conId=1)
            c.tradingClass = "MES"
            return [SimpleNamespace(contract=c, minTick=0.25)]

    monkeypatch.setattr(ib_connection, "get_ib", lambda: IB())
    cache = ContractCache()
    asyncio.run(cache.future_chain(MES))
    asyncio.run(cache.future_chain(MES, expired=True))
    asyncio.run(cache.future_chain(MES, expired=True))
    assert asked == [False, True]


def test_the_history_route_passes_its_end_to_ib(monkeypatch):
    from app.core.ib.contracts import contracts
    from app.services.market.market_service import market_service
    from conftest import api_request

    seen = []

    async def future(con_id):
        return SimpleNamespace(localSymbol="MESH5", symbol="MES")

    async def history(contract, bar_size, duration, use_rth, what="TRADES", end=""):
        seen.append(end)
        return []

    monkeypatch.setattr(contracts, "future", future)
    monkeypatch.setattr(market_service, "get_contract_history", history)
    assert api_request("GET", "/futures/history/5?end=2025-03-21").status_code == 200
    assert api_request("GET", "/futures/history/5").status_code == 200
    assert seen == ["20250322-03:59:59", ""]  # the end of 03-21 in New York, as UTC
    assert api_request("GET", "/futures/history/5?end=soon").status_code == 400


@pytest.mark.parametrize("answer", ["nothing", "short"])
def test_an_expired_contract_is_asked_again_until_its_bars_reach_the_expiry(tmp_path, answer):
    """IB answers with an empty list while it refuses history (a second login)."""
    days = _weekdays(date(2027, 3, 1), date(2027, 6, 30))
    whole = _ib_bars([d for d in days if d <= date(2027, 6, 17)], 110.0)
    bars = {1: _ib_bars(days[:15], 100.0), 2: [] if answer == "nothing" else whole[:20]}
    backend = Backend([_row(H7), _row(M7), _row(U7)], bars | {3: _ib_bars(days, 130.0)})
    kw = dict(today=date(2027, 7, 1), say=lambda *_: None)
    kw["transport"] = httpx.MockTransport(backend.handler)
    missed = fd.fetch("http://x", ["MES"], str(tmp_path), **kw)
    assert any(line.startswith("MES MESM7: expired 2027-06-18, bars end") for line in missed)
    backend.bars[2] = whole
    backend.asked.clear()
    missed = fd.fetch("http://x", ["MES"], str(tmp_path), **kw)
    assert "/futures/history/2" in [p for p, _ in backend.asked]
    assert not any("expired" in line for line in missed)
    backend.asked.clear()
    fd.fetch("http://x", ["MES"], str(tmp_path), **kw)
    assert "/futures/history/2" not in [p for p, _ in backend.asked]  # final now


def test_every_roll_shifts_all_the_prices_before_it():
    """Two rolls: both gaps add up in the oldest prices."""
    days = _weekdays(date(2027, 3, 1), date(2027, 9, 30))
    z7 = _c("MESZ7", date(2027, 12, 17), 4)
    bars = {"MESH7": _bars(days[:15], 100.0), "MESM7": _bars(days, 110.0)}
    bars |= {"MESU7": _bars(days, 130.0), "MESZ7": _bars(days, 160.0)}
    out = fd.stitch(MES, [H7, M7, U7, z7], bars)
    assert [r["gap"] for r in out.rolls] == [pytest.approx(20.0), pytest.approx(30.0)]
    assert out.rows[0]["adj_close"] - out.rows[0]["close"] == pytest.approx(50.0)
    adj = [r["adj_close"] for r in out.rows]
    assert all(b - a == pytest.approx(1.0) for a, b in itertools.pairwise(adj))
