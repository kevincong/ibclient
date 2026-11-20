"""Simulated vs real round trips (backtest/reconcile.py)."""

import pytest
from backtest import reconcile


def _fill(order, symbol, side, shares, price, time, ref="algo:orb", fee=1.0):
    return {
        "orderId": order, "symbol": symbol, "side": side, "shares": shares, "price": price,
        "time": time, "orderRef": ref, "commission": fee, "secType": "STK",
    }  # fmt: skip


def test_round_trips_merge_partials_pair_fifo_and_skip_other_owners():
    fills = [
        _fill(1, "AAA", "BOT", 6, 10.0, "2026-11-20T14:45:00+00:00", fee=0.6),
        _fill(1, "AAA", "BOT", 4, 10.5, "2026-11-20T14:45:01+00:00", fee=0.4),
        _fill(2, "AAA", "SLD", 10, 11.0, "2026-11-20T15:00:00+00:00"),
        _fill(3, "BBB", "SLD", 5, 20.0, "2026-11-20T15:01:00+00:00"),  # a short, still open
        _fill(4, "AAA", "BOT", 99, 1.0, "2026-11-20T15:02:00+00:00", ref="manual:mcp"),
    ]
    closed, still_open = reconcile.round_trips(fills, "algo:orb")
    assert len(closed) == 1
    trip = closed[0]
    assert trip["side"] == "long" and trip["shares"] == 10
    assert trip["entry_price"] == pytest.approx(10.2)  # share-weighted over the partials
    assert trip["entry_time"] == "2026-11-20T14:45:00+00:00"
    assert trip["pnl"] == pytest.approx((11.0 - 10.2) * 10 - 2.0)
    assert still_open == [
        {"symbol": "BBB", "side": "short", "shares": 5.0,
         "entry_time": "2026-11-20T15:01:00+00:00", "entry_price": 20.0}
    ]  # fmt: skip


def test_round_trips_close_a_short_and_split_a_bigger_exit():
    fills = [
        _fill(1, "AAA", "SLD", 10, 50.0, "2026-11-20T14:40:00+00:00", fee=1.0),
        _fill(2, "AAA", "BOT", 10, 48.0, "2026-11-20T14:50:00+00:00", fee=1.0),
        _fill(3, "AAA", "BOT", 4, 47.0, "2026-11-20T14:55:00+00:00", fee=1.0),
        _fill(4, "AAA", "BOT", 6, 47.5, "2026-11-20T14:56:00+00:00", fee=1.0),
        _fill(5, "AAA", "SLD", 10, 49.0, "2026-11-20T15:10:00+00:00", fee=1.0),
    ]
    closed, still_open = reconcile.round_trips(fills, "algo:orb")
    assert [(t["side"], t["shares"]) for t in closed] == [("short", 10), ("long", 4), ("long", 6)]
    assert closed[0]["pnl"] == pytest.approx(20.0 - 2.0)
    assert closed[1]["pnl"] == pytest.approx((49.0 - 47.0) * 4 - 1.0 - 0.4)
    assert still_open == []


def test_match_pairs_nearest_entries_within_the_window():
    real = [
        {"symbol": "AAA", "side": "long", "entry_time": "2026-11-20T14:50:00+00:00", "pnl": -5},
        {"symbol": "BBB", "side": "long", "entry_time": "2026-11-20T15:00:00+00:00", "pnl": 3},
    ]
    sim = [
        {"symbol": "AAA", "side": "long", "entry_time": "2026-11-20T14:52:00+00:00", "pnl": "-7"},
        {"symbol": "AAA", "side": "long", "entry_time": "2026-11-20T14:50:20+00:00", "pnl": "-6"},
        {"symbol": "BBB", "side": "long", "entry_time": "2026-11-20T15:20:00+00:00", "pnl": "4"},
    ]
    rows = reconcile.match(real, sim, seconds=300)
    paired = [
        (r["real"] and r["real"]["symbol"], r["sim"] and r["sim"]["entry_time"]) for r in rows
    ]
    assert ("AAA", "2026-11-20T14:50:20+00:00") in paired  # the nearer of the two
    s = reconcile.summarize(rows)
    assert (s["matched"], s["real_only"], s["sim_only"]) == (1, 1, 2)
    assert s["matched_pnl_gap"] == pytest.approx(-1.0)
    assert s["sim_pnl"] == pytest.approx(-9.0) and s["real_pnl"] == pytest.approx(-2.0)
    report = reconcile.format_report(rows, [])
    assert "matched 1" in report and "real only 1, sim only 2" in report
