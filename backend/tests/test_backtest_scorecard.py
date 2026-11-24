"""The daily paper scorecard (backtest/scorecard.py)."""

import pytest
from backtest import reconcile, scorecard


def fill(n, algo, symbol, side, shares, price, time, fee: float | None = 1.0, order=None):
    return {
        "execId": f"x{n}", "permId": 9000 + n, "orderId": order or n, "symbol": symbol,
        "side": side, "shares": shares, "price": price, "time": time,
        "orderRef": f"algo:{algo}", "commission": fee, "secType": "STK",
    }  # fmt: skip


def row(rows, algo):
    return next(r for r in rows if r["algo"] == algo)


def test_a_position_closed_on_another_day_is_one_trade(tmp_path):
    """Orders come back with the same orderId after a restart: permId tells
    them apart. Without Monday's fills, Tuesday's sale would be a new short."""
    folder = str(tmp_path)
    monday = fill(1, "pairs_stat_arb", "XLK", "BOT", 10, 100, "2026-11-23T15:00:00+00:00", order=7)
    tuesday = fill(2, "pairs_stat_arb", "XLK", "SLD", 10, 103, "2026-11-24T15:00:00+00:00", order=7)
    assert scorecard.save(folder, [monday]) == {"2026-11-23": 1}
    r = row(scorecard.build(folder, "2026-11-23"), "pairs_stat_arb")
    assert (r["trades"], len(r["open"])) == (0, 1)
    scorecard.save(folder, [tuesday])
    r = row(scorecard.build(folder, "2026-11-24"), "pairs_stat_arb")
    assert (r["trades"], r["net"], r["open"]) == (1, 28.0, [])
    # An earlier day's report doesn't see later fills.
    assert row(scorecard.build(folder, "2026-11-23"), "pairs_stat_arb")["trades"] == 0


def test_days_are_new_york_dates(tmp_path):
    evening = fill(1, "soxl_soxs", "SOXL", "BOT", 5, 30, "2026-11-25T01:30:00+00:00")  # 20:30 ET
    assert scorecard.save(str(tmp_path), [evening]) == {"2026-11-24": 1}


def test_saving_again_merges_and_keeps_known_commissions(tmp_path):
    folder, t = str(tmp_path), "2026-11-24T15:00:00+00:00"
    scorecard.save(folder, [fill(1, "orb", "AAPL", "BOT", 3, 350, t, fee=None)])
    assert row(scorecard.build(folder, "2026-11-24"), "orb")["no_commission"] == 1
    scorecard.save(folder, [fill(1, "orb", "AAPL", "BOT", 3, 350, t, fee=1.0)])
    scorecard.save(folder, [fill(1, "orb", "AAPL", "BOT", 3, 350, t, fee=None)])
    scorecard.save(folder, [])  # IB's empty list the next morning erases nothing
    rows = scorecard.load(folder, "2026-11-24")
    assert [r["commission"] for r in rows] == [1.0]


def test_report_shows_idle_algos_totals_and_alarms(tmp_path):
    folder = str(tmp_path)
    scorecard.save(folder, [
        fill(1, "soxl_soxs", "SOXL", "BOT", 26, 37.0, "2026-11-24T14:05:00+00:00"),
        fill(2, "soxl_soxs", "SOXL", "SLD", 26, 34.0, "2026-11-24T14:32:00+00:00"),
        fill(3, "manual", "VOO", "BOT", 1, 600.0, "2026-11-24T14:32:00+00:00") | {"orderRef": "manual:mcp"},
    ])  # fmt: skip
    rows = scorecard.build(folder, "2026-11-24")
    assert {r["algo"] for r in rows} == set(reconcile.EXPECTATIONS)  # not the manual order
    soxl = row(rows, "soxl_soxs")
    assert soxl["net"] == pytest.approx(-80) and soxl["fees"] == pytest.approx(2)
    text = scorecard.format_report("2026-11-24", rows, 1)
    assert "OUTSIDE soxl_soxs: worst real trade today SOXL -80.00, limit -60" in text
    assert "P&L sim - real" not in text  # nothing simulated here
    assert "check(s) wait for more trades or days" in text and "WAIT" not in text


def test_an_options_fill_is_not_a_stock_trade(tmp_path):
    leg = fill(1, "option_regime", "SPY", "SLD", 1, 2.0, "2026-11-24T15:00:00+00:00")
    scorecard.save(str(tmp_path), [leg | {"secType": "OPT"}])
    assert row(scorecard.build(str(tmp_path), "2026-11-24"), "option_regime")["open"] == []
