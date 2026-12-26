"""The daily paper scorecard (backtest/scorecard.py)."""

import dataclasses
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from backtest import __main__ as cli
from backtest import reconcile, scorecard

from app.core.market_calendar import NY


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
        fill(1, "news_sentiment", "SOXL", "BOT", 26, 37.0, "2026-11-24T14:05:00+00:00"),
        fill(2, "news_sentiment", "SOXL", "SLD", 26, 34.0, "2026-11-24T14:32:00+00:00"),
        fill(3, "manual", "VOO", "BOT", 1, 600.0, "2026-11-24T14:32:00+00:00") | {"orderRef": "manual:mcp"},
    ])  # fmt: skip
    rows = scorecard.build(folder, "2026-11-24")
    assert {r["algo"] for r in rows} == set(reconcile.EXPECTATIONS)  # not the manual order
    news = row(rows, "news_sentiment")
    assert news["net"] == pytest.approx(-80) and news["fees"] == pytest.approx(2)
    text = scorecard.format_report("2026-11-24", rows, 1)
    assert "OUTSIDE news_sentiment: worst real trade today SOXL -80.00, limit -45" in text
    assert "P&L sim - real" not in text  # nothing simulated here
    assert "check(s) wait for more trades or days" in text and "WAIT" not in text


def test_an_options_fill_is_not_a_stock_trade(tmp_path):
    leg = fill(1, "option_regime", "SPY", "SLD", 1, 2.0, "2026-11-24T15:00:00+00:00")
    scorecard.save(str(tmp_path), [leg | {"secType": "OPT"}])
    assert row(scorecard.build(str(tmp_path), "2026-11-24"), "option_regime")["open"] == []


def hand(n, symbol, side, shares, price, time, fee=1.0, ref=None):
    return fill(n, "x", symbol, side, shares, price, time, fee) | {"orderRef": ref}


T = "2026-11-24T1{}:00:00+00:00"


@pytest.mark.parametrize("ref", [None, "", "manual:dashboard"])
def test_a_close_by_hand_closes_the_algos_lot(tmp_path, ref):
    folder = str(tmp_path)
    scorecard.save(folder, [
        fill(1, "gap_continuation", "ADI", "SLD", 4, 320, T.format(5)),  # a short
        hand(2, "ADI", "BOT", 4, 317, T.format(8), ref=ref),
        # The next day's entry is a new trade, not a cover of the old lot.
        fill(3, "gap_continuation", "ADI", "BOT", 4, 310, "2026-11-25T15:00:00+00:00"),
    ])  # fmt: skip
    r = row(scorecard.build(folder, "2026-11-24"), "gap_continuation")
    assert (r["trades"], r["net"], r["fees"], r["open"]) == (1, 10.0, 2.0, [])
    assert (r["by_hand"], r["by_hand_net"]) == (1, 10.0)
    assert "(1 closed by hand +10.00)" in scorecard.format_report("2026-11-24", [r], 1)
    r = row(scorecard.build(folder, "2026-11-25"), "gap_continuation")
    assert (r["trades"], [(o["side"], o["shares"]) for o in r["open"]]) == (0, [("long", 4.0)])


def test_shares_held_by_hand_go_first_and_fees_are_split(tmp_path):
    """6 bought by hand + 10 by the algo, 12 sold by hand: 6 were the algo's."""
    folder = str(tmp_path)
    scorecard.save(folder, [
        hand(1, "SPY", "BOT", 6, 500, T.format(4)),
        fill(2, "orb", "SPY", "BOT", 10, 500, T.format(5), fee=2.0),
        hand(3, "SPY", "SLD", 12, 501, T.format(6), fee=4.0),
        hand(4, "QQQ", "SLD", 5, 400, T.format(6)),  # nothing of an algo's here
        hand(5, "SPY", "SLD", 4, 502, T.format(7), fee=None) | {"secType": "OPT"},
    ])  # fmt: skip
    r = row(scorecard.build(folder, "2026-11-24"), "orb")
    # 6 x $1, less 6/10 of the $2 entry and 6/12 of the $4 exit.
    assert (r["trades"], r["net"], r["fees"]) == (1, 2.8, 3.2)
    assert [(o["shares"], o["entry_price"]) for o in r["open"]] == [(4.0, 500.0)]


def test_a_close_in_several_fills_is_one_trade_and_never_closes_more_than_is_held(tmp_path):
    folder = str(tmp_path)
    parts = [hand(n, "SPY", "SLD", 3, 501, T.format(6)) | {"permId": 77} for n in (2, 3, 4)]
    scorecard.save(folder, [
        fill(1, "orb", "SPY", "BOT", 8, 500, T.format(5)), *parts,
        # The ninth share went short by hand; buying it back isn't the algo's.
        hand(5, "SPY", "BOT", 1, 490, T.format(7)),
    ])  # fmt: skip
    r = row(scorecard.build(folder, "2026-11-24"), "orb")
    assert (r["trades"], r["by_hand"], r["open"]) == (1, 1, [])
    assert r["net"] == pytest.approx(8 - 1 - 8 / 3, abs=0.01)


def test_an_algos_own_close_is_not_by_hand(tmp_path):
    folder = str(tmp_path)
    scorecard.save(folder, [
        fill(1, "orb", "SPY", "BOT", 8, 500, T.format(5)),
        fill(2, "orb", "SPY", "SLD", 8, 501, T.format(6)),
        hand(3, "SPY", "SLD", 8, 501, T.format(7)),  # a short by hand, after it was flat
    ])  # fmt: skip
    r = row(scorecard.build(folder, "2026-11-24"), "orb")
    assert (r["trades"], r["by_hand"], r["open"]) == (1, 0, [])


def test_test_fills_listed_in_excluded_json_are_left_out(tmp_path):
    """Paper 2026-11-27: the ORB adoption e2e (F) and the pairs residual e2e
    (BAC / XLF) traded under algo:orb / algo:pairs_stat_arb and counted as
    their trades. Listed in excluded.json, they are left out and reported."""
    import json

    folder = str(tmp_path)
    t = "2026-11-27T17:%02d:00+00:00"
    scorecard.save(
        folder,
        [
            fill(1, "orb", "AVGO", "BOT", 3, 300, t % 1),
            fill(2, "orb", "AVGO", "SLD", 3, 302, t % 2),
            fill(3, "orb", "F", "BOT", 1, 12.27, t % 3),
            fill(4, "orb", "F", "SLD", 1, 12.26, t % 4),
            fill(5, "pairs_stat_arb", "BAC", "SLD", 4, 48.95, t % 5),
            fill(6, "pairs_stat_arb", "BAC", "BOT", 4, 48.99, t % 6),
        ],
    )
    rows = scorecard.build(folder, "2026-11-27")
    assert row(rows, "orb")["trades"] == 2 and row(rows, "pairs_stat_arb")["trades"] == 1
    reason = "e2e 11-27"
    (tmp_path / "excluded.json").write_text(
        json.dumps([{"execId": x, "reason": reason} for x in ("x3", "x4", "x5", "x6")])
    )
    assert scorecard.saved_days(folder, "9999-12-31") == ["2026-11-27"]  # not a day file
    rows = scorecard.build(folder, "2026-11-27")
    orb, pairs = row(rows, "orb"), row(rows, "pairs_stat_arb")
    assert (orb["trades"], orb["net"], orb["excluded"]) == (1, 4.0, 2)
    assert (pairs["trades"], pairs["excluded"], pairs["open"]) == (0, 2, [])
    report = scorecard.format_report("2026-11-27", rows, 1)
    assert "2 test fill(s) left out" in report
    assert "pairs_stat_arb" not in report  # nothing but test fills


def test_the_report_lists_an_algo_that_only_holds(tmp_path):
    folder, day = str(tmp_path), "2026-11-27"
    scorecard.save(folder, [fill(1, "pairs_stat_arb", "XLK", "BOT", 2, 230, f"{day}T17:00:00Z")])
    report = scorecard.format_report(day, scorecard.build(folder, day), 1)
    listed = [line.split()[0] for line in report.splitlines()[2:]]
    assert listed[:2] == ["pairs_stat_arb", "total"]


def _stamp(tmp_path, stamps):
    import json

    (tmp_path / "saved.json").write_text(json.dumps(stamps))


def test_a_lot_open_when_an_early_save_stopped_is_dropped(tmp_path):
    """Paper 11-25: the fills were saved at 16:06, before the after-hours close;
    soxl's 16:00 SOXL lot was sold that evening and the sale is lost. On 11-27
    its next fill opened SOXL again, and the scorecard paired 11-27's sales
    with the old lot (+163 instead of +47). The lot is dropped and reported."""
    folder = str(tmp_path)
    scorecard.save(
        folder,
        [
            fill(1, "soxl_soxs", "SOXL", "BOT", 31, 31.62, "2026-11-25T21:00:28+00:00"),
            fill(2, "soxl_soxs", "SOXL", "BOT", 29, 33.46, "2026-11-27T15:12:12+00:00"),
            fill(3, "soxl_soxs", "SOXL", "SLD", 29, 34.47, "2026-11-27T15:42:20+00:00"),
        ],
    )
    _stamp(
        tmp_path,
        {"2026-11-25": "2026-11-25T16:06:08-05:00", "2026-11-27": "2026-11-27T20:37:00-05:00"},
    )
    assert scorecard.incomplete_days(folder, ["2026-11-25", "2026-11-27"]) == ["2026-11-25"]
    r = row(scorecard.build(folder, "2026-11-27"), "soxl_soxs")
    assert r["trades"] == 1 and r["net"] == round(29 * (34.47 - 33.46) - 2, 2) and r["open"] == []
    assert [(d["symbol"], d["shares"], d["day"]) for d in r["dropped"]] == [
        ("SOXL", 31, "2026-11-25")
    ]
    report = scorecard.format_report("2026-11-27", scorecard.build(folder, "2026-11-27"), 2)
    assert "2026-11-25" in report and "dropped SOXL +31" in report


def test_a_multi_day_hold_across_an_early_save_is_kept(tmp_path):
    """dm holds for weeks: a lot open at an incomplete day whose next fill
    closes it is the same lot, not a lost one. A hand close counts as a close."""
    folder = str(tmp_path)
    hand = {**fill(3, "x", "XLK", "SLD", 10, 108, "2026-11-25T21:30:00+00:00"), "orderRef": ""}
    scorecard.save(
        folder,
        [
            fill(1, "etf_dual_momentum", "SPY", "BOT", 3, 600, "2026-11-24T20:45:00+00:00"),
            fill(2, "etf_dual_momentum", "SPY", "SLD", 3, 606, "2026-11-27T17:45:00+00:00"),
            fill(4, "pairs_stat_arb", "XLK", "BOT", 10, 100, "2026-11-25T15:00:00+00:00"),
            hand,
            fill(5, "pairs_stat_arb", "XLK", "BOT", 10, 101, "2026-11-27T15:00:00+00:00"),
        ],
    )
    _stamp(
        tmp_path,
        {"2026-11-24": "2026-11-24T16:30:00-05:00", "2026-11-25": "2026-11-25T16:30:00-05:00"},
    )
    rows = scorecard.build(folder, "2026-11-27")
    dm, pairs = row(rows, "etf_dual_momentum"), row(rows, "pairs_stat_arb")
    assert dm["trades"] == 1 and dm["dropped"] == []
    assert pairs["all_trades"] == 1 and pairs["dropped"] == []  # closed by hand on 11-25
    assert len(pairs["open"]) == 1  # 11-27's lot is still held


def test_a_file_time_is_recorded_once_so_a_copy_keeps_the_gap(tmp_path):
    """A day saved before saved.json existed is judged by its file time; that
    time is written to saved.json the first time, so copying the folder (which
    resets file times to now) can't make an early save look complete."""
    import os
    import shutil
    from datetime import datetime

    folder = tmp_path / "a"
    scorecard.save(
        str(folder), [fill(1, "soxl_soxs", "SOXL", "BOT", 31, 31.62, "2026-11-25T21:00:28+00:00")]
    )
    (folder / "saved.json").unlink()  # as before PR #153
    early = datetime(2026, 11, 25, 16, 6, tzinfo=scorecard.NY).timestamp()
    os.utime(folder / "2026-11-25.json", (early, early))
    assert scorecard.incomplete_days(str(folder), ["2026-11-25"]) == ["2026-11-25"]
    copy = tmp_path / "b"
    shutil.copytree(folder, copy)  # file times are now
    assert scorecard.incomplete_days(str(copy), ["2026-11-25"]) == ["2026-11-25"]


def test_rows_carry_the_net_at_tiered(tmp_path):
    folder = str(tmp_path)
    buy = {
        **fill(1, "orb", "AAA", "BOT", 200, 30.0, "2026-11-24T15:00:00+00:00"),
        "liquidity": "remove",
    }
    sell = {
        **fill(2, "orb", "AAA", "SLD", 200, 30.1, "2026-11-24T15:05:00+00:00"),
        "liquidity": "remove",
    }
    scorecard.save(folder, [buy, sell])
    r = row(scorecard.build(folder, "2026-11-24"), "orb")
    [t], _ = reconcile.round_trips([buy, sell], "algo:orb")
    assert r["net_tiered"] == r["all_net_tiered"] == t["pnl_tiered"]
    # gross $20; billed $1 + $1 at Fixed; at Tiered both orders take liquidity (venue fee
    # passed through), which on 200 shares costs more than Fixed's $1 minimum
    assert r["all_net"] == 18.0 and r["all_net_tiered"] == round(20.0 - t["fees_tiered"], 2)


def test_an_expectation_since_a_day_judges_only_trades_from_it(tmp_path, monkeypatch):
    """A changed configuration starts its own judge set: trades entered before the
    expectation's `since` and the days before it leave the checks (12-04: ofi's 61 XLF
    trades were pooled with its 125 SOXX ones against an XLF expectation)."""
    folder = str(tmp_path)
    old = [  # 40 losing trades on 12-01, before the change
        f
        for i in range(40)
        for f in (
            fill(2 * i, "orb", "AAPL", "BOT", 1, 100.0, f"2026-12-01T15:{i:02d}:00+00:00"),
            fill(2 * i + 1, "orb", "AAPL", "SLD", 1, 90.0, f"2026-12-01T15:{i:02d}:30+00:00"),
        )
    ]
    new = [  # 40 trades on 12-02 losing $2.00 each (1 + 1 fees, flat price)
        f
        for i in range(40)
        for f in (
            fill(100 + 2 * i, "orb", "AAPL", "BOT", 1, 100.0, f"2026-12-02T15:{i:02d}:00+00:00"),
            fill(101 + 2 * i, "orb", "AAPL", "SLD", 1, 100.0, f"2026-12-02T15:{i:02d}:30+00:00"),
        )
    ]
    scorecard.save(folder, old + new)
    exp = reconcile.Expectation(-2.0, 1.0, (1, 60), 25.0, 40, min_days=1)
    monkeypatch.setitem(reconcile.EXPECTATIONS, "orb", exp)
    pooled = row(scorecard.build(folder, "2026-12-02"), "orb")["checks"]
    assert pooled[0][0] == "OUTSIDE" and "over 80 trades," in pooled[0][1]
    monkeypatch.setitem(reconcile.EXPECTATIONS, "orb", dataclasses.replace(exp, since="2026-12-02"))
    judged = row(scorecard.build(folder, "2026-12-02"), "orb")["checks"]
    assert judged[0] == (
        "OK",
        "real net per trade at Fixed fees -2.00 over 40 trades since 2026-12-02, band -2.32..-1.68",
    )
    assert judged[1] == (
        "OK",
        "real trades per day 40.0 over 1 day(s) since 2026-12-02, band 1..60",
    )
    assert row(scorecard.build(folder, "2026-12-02"), "orb")["all_trades"] == 80  # totals unchanged
    monkeypatch.setitem(reconcile.EXPECTATIONS, "orb", dataclasses.replace(exp, since="2026-12-07"))
    waiting = row(scorecard.build(folder, "2026-12-02"), "orb")["checks"]
    assert waiting[0] == ("WAIT", "real net per trade: no trades since 2026-12-07 yet")


def test_window_counts_each_trade_on_the_day_it_closed_and_only_inside_the_window(tmp_path):
    """--window: per algo over the last N saved days. A lot opened before the window and
    closed inside it counts (its close day); one closed before the window doesn't; what is
    still held at the end is reported open."""
    folder = str(tmp_path)
    scorecard.save(folder, [
        fill(1, "orb", "AAPL", "BOT", 10, 100, "2026-11-23T15:00:00+00:00"),
        fill(2, "orb", "AAPL", "SLD", 10, 101, "2026-11-23T16:00:00+00:00"),  # +8 on 11-23: before the window
        fill(3, "orb", "MSFT", "BOT", 10, 100, "2026-11-23T17:00:00+00:00"),  # opened before the window
        fill(4, "orb", "MSFT", "SLD", 10, 97, "2026-11-24T15:00:00+00:00"),   # -32 on 11-24
        fill(5, "orb", "AAPL", "BOT", 10, 100, "2026-11-25T15:00:00+00:00"),
        fill(6, "orb", "AAPL", "SLD", 10, 102, "2026-11-25T16:00:00+00:00"),  # +18 on 11-25
        fill(7, "orb", "NVDA", "BOT", 5, 100, "2026-11-25T17:00:00+00:00"),   # still held
    ])  # fmt: skip
    days, rows = scorecard.window(folder, "2026-11-25", 2)
    assert days == ["2026-11-24", "2026-11-25"]
    r = row(rows, "orb")
    assert (r["trades"], r["net"], r["fees"]) == (2, -14.0, 4.0)
    assert (r["per_trade"], r["active_days"], r["positive_days"]) == (-7.0, 2, 1)
    assert r["worst_day"] == ("2026-11-24", -32.0)
    assert [lot["symbol"] for lot in r["open"]] == ["NVDA"]
    # An idle algo has a row with no trades, and the report totals every row.
    idle = row(rows, "rsi_pullback")
    assert (idle["trades"], idle["per_trade"], idle["worst_day"]) == (0, None, None)
    text = scorecard.format_window(days, rows)
    assert "2026-11-24..2026-11-25 (2 saved day(s)" in text
    assert "11-24 -32.00" in text and "total" in text
    # The whole history when N exceeds it.
    assert scorecard.window(folder, "2026-11-25", 30)[0] == [
        "2026-11-23",
        "2026-11-24",
        "2026-11-25",
    ]
    assert row(scorecard.window(folder, "2026-11-25", 30)[1], "orb")["net"] == -6.0


def test_window_with_no_saved_day(tmp_path):
    days, rows = scorecard.window(str(tmp_path), "2026-11-25", 5)
    assert days == [] and all(r["trades"] == 0 for r in rows)
    assert scorecard.format_window([], []) == "paper scorecard window: no saved days"


# --- the day as TWS shows it ---

PNL = [{"account": "DU1", "dailyPnL": -729.085, "unrealizedPnL": -529.83, "realizedPnL": -597.632}]
CAD = [
    {"tag": "NetLiquidation", "value": 242355.67, "currency": "CAD", "account": "DU1"},
    {"tag": "ExchangeRate", "value": 1.0, "currency": "CAD", "account": "DU1"},
    {"tag": "ExchangeRate", "value": 1.436774, "currency": "USD", "account": "DU1"},
]
AT = datetime(2026, 12, 23, 17, 7, tzinfo=NY)


def test_tws_shows_the_day_in_the_accounts_currency_with_the_open_positions():
    """2026-12-23: the scorecard said -406.16 (USD, closed trades), TWS -729 (CAD, all of it)."""
    a = scorecard.account_today(PNL, CAD, [], AT)
    assert a == {
        "base": "CAD", "daily": -729.09, "daily_usd": -507.45, "closed_usd": -415.95, "rest_usd": -91.49,
    }  # fmt: skip
    assert scorecard.account_line(a) == (
        "-729.09 CAD = -507.45 USD: closed trades -415.95 (test and manual ones too), the rest, "
        "mostly open positions, -91.49"
    )


def test_a_usd_account_needs_no_rate_and_a_day_without_a_closed_trade_is_zero():
    usd = [{"tag": "NetLiquidation", "value": 1.0, "currency": "USD", "account": "DU1"}]
    a = scorecard.account_today([{"dailyPnL": 12.5, "realizedPnL": None}], usd, [], AT)
    assert (a["daily"], a["closed_usd"], a["rest_usd"]) == (12.5, 0.0, 12.5)
    assert scorecard.account_line(a).startswith("+12.50 USD: closed trades +0.00")


@pytest.mark.parametrize(
    ("pnl", "summary"),
    [
        ([], CAD),  # not connected
        ([{"dailyPnL": None, "realizedPnL": None}], CAD),  # IB hasn't sent it yet
        (PNL, []),
        (PNL, CAD[:2]),  # no rate for the dollar
        (PNL, [*CAD, CAD[0] | {"currency": "EUR"}]),  # two accounts in two currencies
    ],
)
def test_no_figure_rather_than_a_wrong_one(pnl, summary):
    assert scorecard.account_today(pnl, summary, [], AT) is None


@pytest.mark.parametrize(
    ("at", "its_own"),
    [
        ("2026-12-23T04:00:00-05:00", True),
        ("2026-12-23T19:59:59-05:00", True),
        ("2026-12-23T20:00:00-05:00", False),  # Discord's last hourly summary
        ("2026-12-24T16:59:59-05:00", True),
        ("2026-12-24T17:07:00-05:00", False),  # a half day's sessions end at 17:00
        ("2026-12-25T12:00:00-05:00", False),
    ],
)
def test_ibs_figures_are_the_days_own_until_its_last_session_ends(at, its_own):
    assert (
        scorecard.account_today(PNL, CAD, [], datetime.fromisoformat(at)) is not None
    ) is its_own


@pytest.mark.parametrize(("seconds", "settled"), [(1, False), (59, False), (60, True)])
def test_a_fill_moves_ibs_figure_by_hundreds_for_some_seconds(seconds, settled):
    old = fill(1, "orb", "AAPL", "BOT", 3, 350, "2026-12-23T15:00:00+00:00")
    new = old | {"time": (AT - timedelta(seconds=seconds)).isoformat()}
    assert (scorecard.account_today(PNL, CAD, [old, new], AT) is not None) is settled


def test_the_days_last_figures_stay_and_say_what_came_later(tmp_path):
    folder, a = str(tmp_path / "new"), scorecard.account_today(PNL, CAD, [], AT)
    assert scorecard.load_account(folder, "2026-12-23") is None
    scorecard.save_account(folder, a | {"daily": 1.0}, AT - timedelta(hours=6))
    scorecard.save_account(folder, a, AT)
    scorecard.save_account(folder, a | {"daily": 3.0}, AT + timedelta(days=5))
    saved = scorecard.load_account(folder, "2026-12-23")
    assert saved == {"at": "2026-12-23T17:07:00-05:00", **a, "later": 0}
    assert "  TWS at 17:07: -729.09 CAD" in scorecard.format_report("2026-12-23", [], 1, saved)
    times = ("2026-12-23T22:06:59+00:00", "2026-12-23T23:30:00+00:00", "2026-12-24T00:59:00+00:00")
    scorecard.save(folder, [fill(n, "orb", "X", "BOT", 1, 5, t) for n, t in enumerate(times)])
    saved = scorecard.load_account(folder, "2026-12-23")
    text = scorecard.format_report("2026-12-23", [], 1, saved)
    assert saved["later"] == 2 and "  TWS at 17:07, before 2 later fill(s): -729.09" in text


def test_a_folder_that_cant_be_written_goes_without_it(tmp_path):
    tmp_path.chmod(0o500)
    scorecard.save_account(str(tmp_path), {"daily": 1.0}, AT)
    tmp_path.chmod(0o700)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("without", [None, "no answer", "a fill just now"])
def test_the_command_saves_and_prints_it_and_does_without(tmp_path, monkeypatch, capsys, without):
    import httpx

    sold = "2026-12-23T22:06:30+00:00" if without == "a fill just now" else "2026-12-23T16:00:00Z"
    monkeypatch.setattr(scorecard, "today_ny", lambda: "2026-12-23")
    monkeypatch.setattr(cli, "datetime", SimpleNamespace(now=lambda tz: AT))
    fills = [
        fill(1, "orb", "AAPL", "BOT", 3, 350, "2026-12-23T15:00:00+00:00"),
        fill(2, "orb", "AAPL", "SLD", 3, 351, sold),
    ]
    data = {"/orders/executions": fills, "/account/pnl": PNL, "/account/profile": CAD}

    def get(url, timeout):
        path = url.removeprefix("http://b")
        if without == "no answer" and path == "/account/pnl":
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json={"success": True, "data": data[path]})

    monkeypatch.setattr(httpx, "get", get)
    args = SimpleNamespace(window=None, date=None, backend="http://b", json=None)
    args.executions_dir = str(tmp_path)
    cli.cmd_scorecard(args)
    out = capsys.readouterr().out
    assert "orb" in out and "+1.00" in out
    assert ("  TWS at 17:07: -729.09 CAD = -507.45 USD: closed" in out) is (without is None)
    args.date = "2026-12-22"  # another saved day shows its own figure, never today's
    cli.cmd_scorecard(args)
    assert "TWS at" not in capsys.readouterr().out
