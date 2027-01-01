"""The Level 2 recorder, its file format and the edge measurement."""

import asyncio
import random
from datetime import date, datetime, timedelta

import httpx
import pytest
from backtest import book
from backtest.bars import DataStore
from backtest.performance import edge
from backtest.sim import calibrate
from backtest.sim.synth import MarketSim, SimParams
from backtest.sources import fetch

from app.core.market_calendar import NY

DAY = date(2026, 11, 10)  # a Tuesday


def test_levels_merge_exchanges_and_keep_the_best_prices():
    rows = [
        {"price": 10.00, "size": 100},
        {"price": 10.00, "size": 50},  # same price on another exchange
        {"price": 9.99, "size": 200},
        {"price": 9.98, "size": 300},
        {"price": 0, "size": 10},  # an empty row
    ]
    assert book.merge_levels(rows, True, 2) == [(10.00, 150), (9.99, 200)]
    assert book.merge_levels(rows, False, 2) == [(9.98, 300), (9.99, 200)]
    assert book.unpack(book.pack([(10.0, 150.0), (9.99, 200.0)])) == [(10.0, 150.0), (9.99, 200.0)]


def test_recordings_round_trip_and_survive_a_torn_line(tmp_path):
    writer = book.BookWriter(str(tmp_path))
    writer.write(DAY, "ABC", 1000.5, 10.0, 10.02, 0.25, [(10.0, 100)], [(10.02, 60)])
    writer.write(DAY, "ABC", 1005.0, 10.01, 10.03)  # quote-only row
    writer.close()
    with open(tmp_path / str(DAY) / "ABC.csv", "a") as f:
        f.write("1006.0,10.0")  # the process died mid-line
    # A later run appends to the same file without a second header.
    again = book.BookWriter(str(tmp_path))
    again.write(DAY, "ABC", 999.0, 9.99, 10.0, -0.1, [(9.99, 5)], [(10.0, 9)])
    again.close()

    assert book.recorded(str(tmp_path)) == [(DAY, "ABC")]
    rows = book.read(DAY, "ABC", str(tmp_path))
    assert [r.ts for r in rows] == [999.0, 1000.5, 1005.0]  # sorted, torn line dropped
    assert rows[1].imbalance == 0.25 and rows[1].bids == [(10.0, 100.0)]
    assert rows[2].imbalance is None and rows[2].bids == []
    assert rows[1].mid == pytest.approx(10.01)


@pytest.fixture
def recorder(broker, tmp_path, monkeypatch):
    from tools import book_recorder as rec

    monkeypatch.setattr(rec, "RECORD_DIR", str(tmp_path / "book"))
    monkeypatch.setattr(rec, "PRE_DIR", str(tmp_path / "book_pre"))
    monkeypatch.setattr(rec, "SCANNER_DIR", str(tmp_path / "scanner"))
    monkeypatch.setattr(rec, "SYMBOLS", [])
    monkeypatch.setattr(rec, "DEPTH_LINES", 2)
    now = {"t": datetime(2026, 11, 10, 10, 0, tzinfo=NY)}
    monkeypatch.setattr(rec, "now_ny", lambda: now["t"])
    scanner = {"symbols": ["AAA", "BBB", "OTCX", "PENNY", "CCC"]}
    hot: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/watchlist/top-trade-rate":
            return httpx.Response(200, json={"success": True, "data": scanner})
        if request.url.path == "/watchlist/scan/HOT_BY_VOLUME":
            hot.append(dict(request.url.params))
            return httpx.Response(200, json={"success": True, "data": {"symbols": ["CCC", "BBB"]}})
        return broker.handler(request)

    for symbol, price in (
        ("AAA", 50.0),
        ("BBB", 20.0),
        ("OTCX", 40.0),
        ("PENNY", 1.5),
        ("CCC", 9.0),
    ):
        broker.quotes[symbol] = {
            "bid": price - 0.01,
            "ask": price + 0.01,
            "last": price,
            "live": True,
        }
        broker.depth[symbol] = {
            "bids": [{"price": price - 0.01, "size": 300}, {"price": price - 0.01, "size": 100}],
            "asks": [{"price": price + 0.01, "size": 100}],
        }
    broker.contracts["OTCX"] = {"symbol": "OTCX", "stockType": "COMMON", "primaryExchange": "PINK"}
    algo = rec.BookRecorder()
    algo.backend.http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    algo.now, algo.scanner, algo.dir = now, scanner, str(tmp_path / "book")
    algo.pre_dir, algo.hot = str(tmp_path / "book_pre"), hot
    return algo


def test_recorder_saves_the_book_and_never_trades(recorder, broker):
    async def go():
        await recorder.refresh_watch()
        await recorder.poll_depth()
        await recorder.close()

    asyncio.run(go())
    assert recorder.watching == ["AAA", "BBB"]  # scanner order, two depth lines
    rows = book.read(DAY, "AAA", recorder.dir)
    assert len(rows) == 1
    assert (rows[0].bid, rows[0].ask) == (49.99, 50.01)
    assert rows[0].bids == [(49.99, 400.0)] and rows[0].asks == [(50.01, 100.0)]
    assert rows[0].imbalance == pytest.approx(0.6)  # (400 - 100) / 500
    assert broker.orders == []
    assert not any(r.method == "POST" for r in broker.requests)


def test_recorder_rotates_skips_ineligible_and_follows_with_quotes(recorder, broker):
    async def go():
        await recorder.refresh_watch()  # AAA, BBB
        await recorder.refresh_watch()  # OTCX and PENNY are not eligible: CCC, then AAA again
        second = list(recorder.watching)
        await recorder.poll_followed()
        await recorder.close()
        return second

    second = asyncio.run(go())
    assert second == ["CCC", "AAA"]
    assert set(recorder.following) == {"BBB"}  # left its depth turn: quote track
    rows = book.read(DAY, "BBB", recorder.dir)
    assert len(rows) == 1 and rows[0].imbalance is None and rows[0].bid == 19.99


def test_recorder_saves_the_days_scanner_names_for_backtests(recorder, tmp_path):
    scanner_dir = tmp_path / "scanner"
    scanner_dir.mkdir()
    (scanner_dir / f"{DAY}.json").write_text('["ZZZ", "AAA"]')  # from fetch --scanner

    async def go():
        await recorder.refresh_watch()
        recorder.scanner["symbols"] = ["DDD", "AAA", "EEE"]  # a later scan
        await recorder.refresh_watch()
        await recorder.close()

    asyncio.run(go())
    # Merged with the saved list, first seen first; the backtester reads it as the day's universe.
    expected = ["ZZZ", "AAA", "BBB", "OTCX", "PENNY", "CCC", "DDD", "EEE"]
    assert DataStore(str(tmp_path)).scanner(DAY) == expected
    assert not list(scanner_dir.glob("*.tmp"))


def test_recorder_pauses_outside_rth_and_without_live_data(recorder, broker):
    async def go():
        await recorder.refresh_watch()
        assert recorder.watching
        broker.data_live = False
        recorder.backend._data_checked_at = float("-inf")
        await recorder.refresh_watch()
        assert recorder.watching == [] and "not live" in recorder._paused
        broker.data_live = True
        recorder.backend._data_checked_at = float("-inf")
        recorder.now["t"] = datetime(2026, 11, 10, 17, 0, tzinfo=NY)
        await recorder.refresh_watch()
        assert recorder.watching == [] and "regular session" in recorder._paused
        await recorder.poll_depth()
        await recorder.close()

    asyncio.run(go())


def test_recorder_before_the_open_has_its_own_files_and_lines(recorder, tmp_path):
    """07:00-09:28 with three books, in book_pre; the day's scanner universe is left alone."""
    recorder.now["t"] = datetime(2026, 11, 10, 7, 0, tzinfo=NY)

    async def go():
        await recorder.refresh_watch()
        await recorder.poll_depth()
        assert recorder.watching == ["AAA", "BBB", "CCC"]
        # the turn is cut at 09:28, before the next refresh: nothing more is read or written
        recorder.now["t"] = datetime(2026, 11, 10, 9, 28, tzinfo=NY)
        await recorder.poll_depth()
        await recorder.refresh_watch()
        assert recorder.watching == [] and recorder._paused
        # the regular session starts clean: two lines, no quote track of the pre-market names
        recorder.now["t"] = datetime(2026, 11, 10, 9, 30, tzinfo=NY)
        recorder.scanner["symbols"] = ["BBB"]
        await recorder.refresh_watch()
        assert recorder.watching == ["BBB"] and recorder.following == {}
        await recorder.poll_depth()
        await recorder.close()

    asyncio.run(go())
    assert [len(book.read(DAY, s, recorder.pre_dir)) for s in ("AAA", "BBB", "CCC")] == [1, 1, 1]
    assert [len(book.read(DAY, s, recorder.dir)) for s in ("AAA", "BBB", "CCC")] == [0, 1, 0]
    assert recorder.hot == [], "asked for the stand-in although the list had names"
    assert DataStore(str(tmp_path)).scanner(DAY) == ["BBB"]


def test_recorder_takes_hot_by_volume_when_the_list_is_empty_before_the_open(recorder):
    recorder.scanner["symbols"] = []

    async def go(hour, minute):
        recorder.now["t"] = datetime(2026, 11, 10, hour, minute, tzinfo=NY)
        await recorder.refresh_watch()
        return list(recorder.watching)

    async def both():
        early, rth = await go(7, 0), await go(9, 30)
        await recorder.close()
        return early, rth

    assert asyncio.run(both()) == (["CCC", "BBB"], [])  # never in the regular session
    assert [q["price_above"] for q in recorder.hot] == ["5"]


@pytest.mark.parametrize(
    ("start", "hhmm", "expected"),
    [
        ("07:00", (6, 59), None),
        ("07:00", (7, 0), "PRE"),
        ("07:00", (9, 27), "PRE"),
        ("07:00", (9, 28), None),
        ("07:00", (17, 0), None),
        ("", (8, 0), None),
        ("", (10, 0), "RTH"),
    ],
)
def test_what_the_recorder_records_when(monkeypatch, start, hhmm, expected):
    from tools import book_recorder as rec

    monkeypatch.setattr(rec, "PRE_FROM", start)
    monkeypatch.setattr(rec, "now_ny", lambda: datetime(2026, 11, 10, *hhmm, tzinfo=NY))
    assert rec.period() == expected
    monkeypatch.setattr(rec, "now_ny", lambda: datetime(2026, 11, 26, *hhmm, tzinfo=NY))
    assert rec.period() is None  # Thanksgiving


def test_a_turn_ends_with_its_period(recorder, monkeypatch):
    """The five-minute turn begun at 09:25 must not run into the open: the loop refreshes at
    09:28 instead of 09:30."""
    from tools import book_recorder as rec

    recorder.now["t"] = datetime(2026, 11, 10, 9, 25, tzinfo=NY)
    refreshed, real = [], recorder.refresh_watch

    async def refresh():
        refreshed.append(f"{recorder.now['t']:%H:%M}")
        await real()
        if len(refreshed) == 2:
            recorder._running = False

    async def sleep(seconds):
        recorder.now["t"] += timedelta(seconds=seconds)

    monkeypatch.setattr(recorder, "refresh_watch", refresh)
    monkeypatch.setattr(rec.asyncio, "sleep", sleep)
    recorder._running = True
    asyncio.run(recorder._scan_loop())
    assert refreshed == ["09:25", "09:28"]


def test_recorder_skips_an_unusable_book(recorder, broker):
    broker.depth["AAA"] = {"bids": [{"price": 50.0, "size": 10}], "asks": []}  # one-sided

    async def go():
        await recorder.refresh_watch()
        await recorder.poll_depth()
        await recorder.close()

    asyncio.run(go())
    assert book.read(DAY, "AAA", recorder.dir) == []
    assert len(book.read(DAY, "BBB", recorder.dir)) == 1


def test_book_recorder_is_registered_as_a_non_trading_algo():
    from app.services.algos.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "book_recorder")
    assert entry["trades"] is False and entry["script"] == "tools/book_recorder.py"


def _row(ts, mid, imbalance=None):
    return book.BookRow(ts, mid - 0.01, mid + 0.01, imbalance, [], [])


def test_measure_series_needs_a_price_after_the_read_and_dedupes_signals():
    # 20 reads leaning hard to the bid while the mid climbs a cent a second,
    # then a quote track 5 s apart, then nothing.
    rows = [_row(float(t), 100 + 0.01 * t, 0.8) for t in range(20)]
    rows += [_row(float(t), 100 + 0.01 * t) for t in range(20, 60, 5)]
    out = edge.measure_series(rows, (5, 30, 600), 0.5, 0.35)
    assert out["reads"] == 20
    assert out["single"][5].n == 20 and out["mean"][5].n == 16  # the mean needs 5 reads
    assert out["single"][30].n == 20  # served by the quote track
    assert out["single"][600].n == 0  # nothing recorded 10 minutes later
    assert len(out["signals"][30]) == 1  # one signal, not one per read
    move, half_spread = out["signals"][30][0]
    assert move > 0 and half_spread == pytest.approx(1.0, rel=0.01)


def test_a_gap_restarts_the_entry_window():
    rows = [_row(float(t), 100.0, 0.9) for t in (0, 1, 2, 3, 20, 21, 22, 23, 24, 29)]
    out = edge.measure_series(rows, (5,), 0.5, 0.35)
    assert out["mean"][5].n == 1  # only the read at t=24 closes a 5-read window


def test_edge_measurement_recovers_the_simulators_edge(tmp_path):
    store = DataStore(str(tmp_path / "data"))
    fetch.generate(store, ["AAA", "BBB"], 1, DAY, 3)
    day = store.days()[0]
    sim = MarketSim(store, SimParams(edge=0.3, seed=9))
    writer = book.BookWriter(str(tmp_path / "book"))
    for symbol in ("AAA", "BBB"):
        for r in edge.simulated_rows(sim, symbol, day):
            writer.write(day, symbol, r.ts, r.bid, r.ask, r.imbalance)
    writer.close()

    result = edge.measure(str(tmp_path / "book"), str(tmp_path / "data"), horizons=(60,))
    assert result["symbol_days"] == 2 and result["reads"] > 40_000
    assert [row["edge"] for row in result["calibration"]] == [0.0, 0.1, 0.2, 0.3]
    assert 0.2 < result["sim_edge"] < 0.4
    text = edge.format_report(result)
    assert "sim.edge 0." in text and "Too little data" in text


def test_robust_stats_show_when_a_few_symbol_days_carry_the_mean():
    def part(label, moves):
        return {"label": label, "signals": {5: [(m, 1.0) for m in moves]}}

    # one day carries the mean; ten more days with 10 signals each average zero
    parts = [part("d0 BIG", [100.0, 80.0])]
    parts += [part(f"d{i} X", [1.0, -1.0] * 5) for i in range(1, 11)]
    parts += [part("d11 Y", [5.0]), part("d12 Z", [4.0]), part("d13 W", [])]
    r = edge._robust(parts, 5)
    assert r["median_bps"] == 1.0  # 104 moves: 50 at -1, 50 at +1, then 4, 5, 80, 100
    assert r["trimmed_bps"] < 0.2  # 10 cut at each end, the outliers among them
    assert [label for label, _ in r["top_days"]] == ["d0 BIG", "d11 Y", "d12 Z"]
    assert r["ex_top_bps"] == pytest.approx(0.0) and r["ex_top_signals"] == 100
    assert r["top_share"] == pytest.approx(1.0)  # everything above zero is in the top 3
    for p in parts:
        p |= {"reads": 1, "single": {5: edge.Corr()}, "mean": {5: edge.Corr()}}
    summary = edge._summary(parts, (5,), random.Random(1))
    assert summary["horizons"][0]["move_bps"] > 1.5  # the plain mean looks like an edge
    assert edge._robust([part("d0 A", [])], 5) == {}
    # a negative mean: the top days are the ones pulling it down
    neg = edge._robust([part("a", [-50.0]), part("b", [1.0, 1.0]), part("c", [-1.0])], 5)
    assert [label for label, _ in neg["top_days"]][:2] == ["a", "c"] and neg[
        "top_share"
    ] == pytest.approx(1.0)


def test_edge_report_shows_the_robust_block():
    base = {
        "reads": 1000,
        "book_dir": "b",
        "days": 1,
        "symbol_days": 1,
        "enter": 0.6,
        "last_min": 0.45,
        "calibration": [],
    }
    row = {
        "horizon": 5,
        "reads": 1000,
        "corr": 0.1,
        "corr_interval": None,
        "corr_mean": 0.1,
        "corr_mean_interval": None,
        "signals": 3,
        "hit_rate": 1.0,
        "move_bps": 2.0,
        "move_t": 1.0,
        "half_spread_bps": 1.0,
        "robust": {
            "median_bps": 1.0,
            "trimmed_bps": 1.5,
            "ex_top_bps": None,
            "ex_top_signals": 0,
            "top_days": [("2026-11-30 AAA", 6.0)],
            "top_share": 1.0,
        },
    }
    text = edge.format_report(base | {"horizons": [row]})
    assert "carried by a few" in text and "2026-11-30 AAA +6" in text and "100%" in text


def test_edge_report_without_recordings(tmp_path):
    result = edge.measure(str(tmp_path / "nothing"))
    assert "no book recordings" in edge.format_report(result)


def test_calibrate_compares_recorded_and_simulated_books(tmp_path):
    """A recording made from the simulator itself compares as identical, and
    symbol-days without bars are reported, not dropped silently."""
    store = DataStore(str(tmp_path / "data"))
    fetch.generate(store, ["AAA"], 1, DAY, 3)
    day = store.days()[0]
    sim = MarketSim(store, SimParams())
    writer = book.BookWriter(str(tmp_path / "book"))
    for r in edge.simulated_rows(sim, "AAA", day)[:1500]:
        writer.write(day, "AAA", r.ts, r.bid, r.ask, r.imbalance)
        writer.write(day, "NOBARS", r.ts, r.bid, r.ask, r.imbalance)
    writer.close()

    result = calibrate.compare(str(tmp_path / "book"), str(tmp_path / "data"))
    (pair,) = result["pairs"]
    assert pair["symbol"] == "AAA" and pair["reads"] == 1500
    assert pair["real"]["imb_sd"] == pytest.approx(pair["sim"]["imb_sd"], abs=0.01)
    assert pair["real"]["signals_hr"] == pair["sim"]["signals_hr"]
    assert result["no_bars"] == [(day, "NOBARS")]
    text = calibrate.format_report(result)
    assert "persistence after 30 s" in text and "NOBARS" in text
    assert "left out" not in text


def test_calibrate_reports_the_symbol_days_its_floor_leaves_out(tmp_path):
    """A watch of ~1 minute (top trade rate's books) falls under the default floor: it is counted and named as left
    out, and a lower --min-reads compares it (12-07: the default left out 1,097 of book_ttr's 1,191 symbol-days)."""
    store = DataStore(str(tmp_path / "data"))
    fetch.generate(store, ["AAA"], 1, DAY, 3)
    day = store.days()[0]
    writer = book.BookWriter(str(tmp_path / "book"))
    for r in edge.simulated_rows(MarketSim(store, SimParams()), "AAA", day)[:80]:
        writer.write(day, "AAA", r.ts, r.bid, r.ask, r.imbalance)
    writer.close()

    result = calibrate.compare(str(tmp_path / "book"), str(tmp_path / "data"))
    assert result["pairs"] == [] and result["too_few"] == 1
    assert "left out: 1 symbol-day(s) under 200 reads" in calibrate.format_report(result)
    result = calibrate.compare(str(tmp_path / "book"), str(tmp_path / "data"), min_reads=60)
    assert [p["reads"] for p in result["pairs"]] == [80] and result["too_few"] == 0


def test_calibrate_counts_signals_by_top_trade_rates_own_rule():
    """The signal rate is the algo's: its thresholds, and only a fresh lean (the
    5-read mean seen calm first in the same watch); a gap starts a new watch."""
    import inspect
    import re

    import top_trade_rate_algo as ttr

    source = inspect.getsource(ttr)  # the shipped defaults (conftest patches the module's)

    def default(var):
        return float(re.search(rf'"{var}", "([0-9.]+)"', source).group(1))

    assert (
        default("TTR_ENTER_IMBALANCE"),
        default("TTR_ENTER_LAST_MIN"),
        default("TTR_FRESH_LEAN_BELOW"),
    ) == (calibrate.ENTER, calibrate.LAST_MIN, calibrate.CALM_BELOW)

    def rows(values, start=0.0):
        return [(start + i, 10.0, 10.01, x) for i, x in enumerate(values)]

    standing = rows([0.8] * 60)  # leaning since before the watch: never a signal
    assert calibrate.series_stats(standing)["signals"] == 0
    fresh = rows([0.0] * 5 + [0.8] * 55)  # calm, then a lean: one signal, then spent
    assert calibrate.series_stats(fresh)["signals"] == 1
    mild = rows([0.0] * 5 + [0.55] * 55)  # past the old 0.5 / 0.35 rule, not the algo's 0.6
    assert calibrate.series_stats(mild)["signals"] == 0
    # calm in one watch, the lean in the next (a 10 s gap): not fresh in that watch
    split = rows([0.0] * 10) + rows([0.8] * 50, start=20.0)
    assert calibrate.series_stats(split)["signals"] == 0


def test_calibrate_pools_the_signal_rate_across_symbol_days():
    one = {"signals": 3, "hours": 1.0}
    none = {"signals": 0, "hours": 0.5}
    members = [
        {
            s: {
                **v,
                **{k: 0.0 for k, _, _ in calibrate.STATS if k != "signals_hr"},
                "signals_hr": v["signals"] / v["hours"],
            }
            for s, v in (("real", d), ("sim", d))
        }
        for d in (one, none, none)
    ]
    assert calibrate._medians(members, "real")["signals_hr"] == pytest.approx(3 / 2.0)


def test_calibrate_says_what_to_fetch_when_nothing_matches(tmp_path):
    writer = book.BookWriter(str(tmp_path / "book"))
    for i in range(300):
        writer.write(DAY, "ZZZ", 1000.0 + i, 10.0, 10.01, 0.1)
    writer.close()
    text = calibrate.format_report(
        calibrate.compare(str(tmp_path / "book"), str(tmp_path / "data"))
    )
    assert "fetch --symbols ZZZ" in text
