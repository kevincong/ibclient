"""Top trade rate: ranking the scanner's names for the depth lines, and its
use by the algo."""

import asyncio

import pytest
import top_trade_rate_algo as sr

from tests.test_algos import _ttr_algo, _ttr_market, _zigzag


def _c(symbol, rank=0, size=4, **kw):
    return sr.RankCandidate(symbol=symbol, scan_rank=rank, scan_size=size, **kw)


def test_tight_spread_and_a_range_that_pays_for_it_rank_first():
    good = _c("GOOD", 3, spread_bps=2.0, range_bps=30.0, dollar_volume=5e6)
    wide = _c("WIDE", 0, spread_bps=15.0, range_bps=30.0, dollar_volume=5e6)
    still = _c("STILL", 1, spread_bps=2.0, range_bps=2.5, dollar_volume=5e6)
    ranked = sr.rank_score([wide, still, good])
    assert next(c.symbol for c in ranked) == "GOOD"
    assert good.parts["cost"] > wide.parts["cost"]
    assert good.parts["move"] > still.parts["move"]


def test_a_fast_move_either_way_ranks_above_a_quiet_name():
    """The algo trades both sides: a sharp fall counts as much as a rise."""
    base = {"spread_bps": 3.0, "range_bps": 20.0, "sigma_bps": 10.0, "dollar_volume": 1e6}
    up = _c("UP", 1, trend_bps=+60.0, **base)
    down = _c("DOWN", 1, trend_bps=-60.0, **base)
    quiet = _c("QUIET", 1, trend_bps=2.0, mid_move_bps=1.0, **base)
    ranked = sr.rank_score([quiet, up, down])
    assert [c.symbol for c in ranked][-1] == "QUIET"
    assert up.parts["trend"] == pytest.approx(down.parts["trend"])
    assert up.parts["trend"] > 0.9
    assert quiet.parts["trend"] < 0.15


def test_a_volume_surge_against_its_own_normal_ranks_higher():
    base = {"spread_bps": 3.0, "range_bps": 20.0, "sigma_bps": 10.0, "dollar_volume": 1e6}
    hot = _c("HOT", 1, surge=5.0, **base)
    usual = _c("USUAL", 1, surge=1.0, **base)
    ranked = sr.rank_score([usual, hot])
    assert [c.symbol for c in ranked] == ["HOT", "USUAL"]
    assert hot.parts["surge"] == 1.0 and usual.parts["surge"] == 0.0


def test_unknown_parts_count_as_neutral():
    (c,) = sr.rank_score([_c("NEW", 0, size=1)])
    assert all(c.parts[k] == 0.5 for k in ("cost", "move", "trend", "surge", "activity"))


def test_bar_stats():
    bars = [
        {"open": 100, "high": 100.2, "low": 99.9, "close": 100.0 + 0.01 * i, "volume": 1000}
        for i in range(40)
    ]
    bars[-4]["volume"] = bars[-3]["volume"] = bars[-2]["volume"] = 3000  # the last 3 done minutes
    bars[-1]["volume"] = 10  # forming: ignored by the surge
    stats = sr.rank_bar_stats(bars)
    assert stats["range_bps"] == pytest.approx(0.3 / 100.3 * 1e4, rel=0.01)
    assert stats["sigma_bps"] == pytest.approx(1.0, rel=0.05)  # a cent a minute on $100 = 1 bp
    assert stats["trend_bps"] == pytest.approx(0.05 / 100.34 * 1e4, rel=0.01)
    assert stats["surge"] == pytest.approx(3.0)
    assert stats["dollar_volume"] > 0
    assert sr.rank_bar_stats(bars[:3]) == dict.fromkeys(stats)


def test_mid_tracker_needs_enough_history_and_forgets():
    t = sr.MidTracker()
    t.add("A", 1000.0, 9.99, 10.01)
    t.add("A", 1010.0, 10.00, 10.02)
    assert t.move_bps("A", 1010.0) is None  # 10 s: too short
    t.add("A", 1040.0, 10.04, 10.06)
    assert t.move_bps("A", 1040.0) == pytest.approx(50.0)  # 10.00 -> 10.05
    t.add("A", 1040.0, 10.06, 10.04)  # crossed: ignored
    t.forget(set())
    assert t.move_bps("A", 1040.0) is None


@pytest.fixture
def ranked_algo(broker, monkeypatch):
    tt, algo = _ttr_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "RANK_DEPTH", True)
    monkeypatch.setattr(tt, "RANK_TOP", 3)
    monkeypatch.setattr(tt, "DEPTH_LINES", 2)
    names = ["S0", "S1", "S2", "S3", "S4", "S5"]
    _ttr_market(broker, names)
    for i, s in enumerate(names):  # S5 the tightest, S0 the widest
        mid = broker.quotes[s]["last"]
        half = 0.01 * (6 - i)
        broker.quotes[s] |= {"bid": round(mid - half, 2), "ask": round(mid + half, 2), "live": True}
    return tt, algo, names


def test_depth_follows_each_scans_best_ranked_names(ranked_algo, monkeypatch):
    """Each scan the lines go to that minute's best-ranked names: a name that
    stays at the top keeps its line (and its reads), a name that leaves the
    scanner gives it up at once, and each watch's end is logged with why."""
    tt, algo, names = ranked_algo
    clock_now = {"t": 1000.0}
    monkeypatch.setattr(tt.clock, "monotonic", lambda: clock_now["t"])
    rows = []
    monkeypatch.setattr(tt.run_logger, "append_csv", lambda name, row: rows.append(row))

    async def run():
        await algo.refresh_watch(names)
        first = list(algo.watching)
        algo.watching[first[0]].samples.append(0.1)  # a read to carry over
        clock_now["t"] += 60
        await algo.refresh_watch(names)  # same list: same names keep their lines
        same = dict(algo.watching)
        clock_now["t"] += 60
        await algo.refresh_watch([s for s in names if s != "S5"])  # the top name left the list
        after = list(algo.watching)
        await algo.backend.aclose()
        return first, same, after

    first, same, after = asyncio.run(run())
    top = [c.symbol for c in algo.ranked]
    assert set(first) == {"S5", "S4"}  # tightest spreads rank best
    assert list(same) == first and 0.1 in same[first[0]].samples
    assert "S5" not in after and len(after) == 2 and set(after) == set(top[:2])
    ends = {r["symbol"]: r["event"] for r in rows if str(r.get("event", "")).startswith("end")}
    assert ends == {"S5": "end: off scanner"}
    assert not set(after) & {"S0", "S1", "S2"}  # the bottom never gets depth


def test_untradeable_names_never_take_a_top_place(ranked_algo, broker):
    """The universe guard runs before the ranking: an OTC listing or a name
    under the price floor, however well it scores, leaves no slot empty."""
    _tt, algo, names = ranked_algo
    broker.contracts["S5"] = {"symbol": "S5", "stockType": "COMMON", "primaryExchange": "PINK"}
    broker.history["S4"] = _zigzag(1.5)

    async def run():
        await algo.refresh_watch(names)
        await algo.backend.aclose()

    asyncio.run(run())
    ranked = [c.symbol for c in algo.ranked]
    assert "S5" not in ranked and "S4" not in ranked
    assert len(algo.watching) == 2


def test_ranking_reuses_its_bars_for_the_stop_width(ranked_algo, broker):
    _tt, algo, names = ranked_algo

    async def run():
        await algo.refresh_watch(names)
        await algo.backend.aclose()

    asyncio.run(run())
    history = [r for r in broker.requests if r.url.path.startswith("/market/history/")]
    assert len(history) == len(names)  # one read per name, none again for the watched ones
    assert algo._bars == {}


def test_ranking_logs_every_ranked_name(ranked_algo, monkeypatch):
    tt, algo, names = ranked_algo
    rows = []
    monkeypatch.setattr(tt.run_logger, "append_csv", lambda name, row: rows.append((name, row)))

    async def run():
        await algo.refresh_watch(names)
        await algo.backend.aclose()

    asyncio.run(run())
    assert {name for name, _ in rows} == {"top_trade_rate_rank", "top_trade_rate_turns"}
    rows = [(name, r) for name, r in rows if name == "top_trade_rate_rank"]
    assert sorted(r["symbol"] for _, r in rows) == sorted(names)
    assert sum(r["watched"] for _, r in rows) == 3
    # depth: the names given a line this scan, decided after the ranking (12-04: "watched" = the
    # top 6 was read as the names holding ttr's one depth line)
    assert {r["symbol"] for _, r in rows if r["depth"]} == set(algo.watching)
    assert sum(r["depth"] for _, r in rows) == 2 < sum(r["watched"] for _, r in rows)
    assert all(r["ny"].endswith(("-05:00", "-04:00")) for _, r in rows)
    assert all(r["mid"] for _, r in rows)
    assert {"p_trend", "p_surge", "trend_bps", "surge"} <= set(rows[0][1])


def test_watches_open_at_the_session_end_get_an_end_row(ranked_algo, monkeypatch):
    """12-02..12-03: the turns file had no end row for a watch the session's end cut off, so a
    span read from it ran on to the name's next turn. Each such watch now ends at the session end."""
    tt, algo, names = ranked_algo
    rows = []
    monkeypatch.setattr(tt.run_logger, "append_csv", lambda name, row: rows.append(row))

    async def run():
        await algo.refresh_watch(names)
        held = set(algo.watching)
        algo._end_session_turns()
        await algo.backend.aclose()
        return held

    held = asyncio.run(run())
    ends = {r["symbol"] for r in rows if r.get("event") == "end: session end"}
    assert ends == held and len(held) == 2
    assert algo.watching == {} and algo._open_turns == set()
