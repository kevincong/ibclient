"""Markouts of real fills against the mid after them (backtest/markout.py)."""

import json
import os
from datetime import datetime

from backtest import columnar, markout

from app.core.market_calendar import NY

DAY = "2026-12-01"


def ts(hms: str) -> float:
    return datetime.fromisoformat(f"{DAY}T{hms}-05:00").timestamp()


def write_quotes(root, folder, symbol, quotes):
    """quotes: [(HH:MM:SS bar start, bid, ask)] as 5-second BID_ASK bars."""
    rows = [
        {"date": f"{DAY} {hms}-05:00", "open": b, "high": a, "low": b, "close": a, "volume": -1}
        for hms, b, a in quotes
    ]
    columnar.write_rows(
        os.path.join(root, folder, DAY, f"{symbol}_bid_ask.csv"),
        ["date", "open", "high", "low", "close", "volume"],
        rows,
    )


def fill(exec_id, side, price, hms, symbol="AAA", ref="algo:x", pnl=None, perm=None):
    return {
        "execId": exec_id,
        "time": datetime.fromisoformat(f"{DAY}T{hms}-05:00").astimezone().isoformat(),
        "symbol": symbol,
        "secType": "STK",
        "side": side,
        "shares": 100.0,
        "price": price,
        "permId": perm or exec_id,
        "orderRef": ref,
        "realizedPNL": pnl,
        "liquidity": "remove",
    }


def setup(tmp_path, fills, excluded=()):
    ex = tmp_path / "executions"
    ex.mkdir()
    (ex / f"{DAY}.json").write_text(json.dumps(fills))
    if excluded:
        (ex / "excluded.json").write_text(json.dumps([{"execId": e} for e in excluded]))
    return str(ex)


def test_signed_markout_and_drift_by_side_and_horizon(tmp_path):
    # mid 10.00 before the fill, 10.04 in the next bar, 9.98 a minute on; the 300 s bar is missing
    q = [
        ("09:59:55", 9.99, 10.01),
        ("10:00:00", 10.05, 10.07),  # the fill's own bar: never mid0
        ("10:00:05", 10.03, 10.05),
        ("10:01:00", 9.97, 9.99),
    ]
    write_quotes(tmp_path, "markout_5s", "AAA", q)
    ex = setup(
        tmp_path,
        [
            fill("b", "BOT", 10.01, "10:00:00"),  # bought at the ask; mid0 = the bar before
            fill("s", "SLD", 9.99, "10:00:00", pnl=5.0, perm="s2"),  # sold at the bid, a close
        ],
    )
    rows = {
        r["order"]: r
        for r in markout.measure(
            markout.load([DAY], ex), markout.MidBook(markout.quote_dirs(str(tmp_path)))
        )
    }
    buy, sell = rows["b"], rows["s2"]
    assert round(buy["mk"][5], 6) == round((10.04 - 10.01) / 10.01 * 1e4, 6)  # +30 bp: the mid rose
    assert round(sell["mk"][5], 6) == round(-(10.04 - 9.99) / 9.99 * 1e4, 6)  # sold before the rise
    assert (buy["mid0"], buy["mid0_source"]) == (10.0, "bar_before")
    assert round(buy["drift"][5], 6) == round((10.04 - 10.00) / 10.00 * 1e4, 6)  # spread left out
    assert round(buy["paid"], 6) == round((10.01 - 10.0) / 10.0 * 1e4, 6)
    assert round(buy["mk"][60], 6) == round((9.98 - 10.01) / 10.01 * 1e4, 6)
    assert buy["mk"][300] is None and buy["drift"][300] is None  # no bar: not measured, not 0
    assert (buy["leg"], sell["leg"]) == ("open", "close")
    text = markout.report(list(rows.values()), min_n=1)
    assert "x open" in text and "x close" in text and "+30.0" in text and "bar_before" in text


def test_mid0_is_the_arrival_quote_else_the_stop_quote(tmp_path):
    write_quotes(
        tmp_path, "markout_5s", "AAA", [("09:59:55", 9.0, 9.02), ("10:00:05", 10.03, 10.05)]
    )
    arrival = fill("a", "BOT", 10.02, "10:00:01") | {
        "arrivalBid": 10.0,
        "arrivalAsk": 10.02,
        "arrivalAgeS": 0.2,
        "arrivalSource": "quote",
    }
    stop = fill("s", "SLD", 9.95, "10:00:02", pnl=-5.0) | {
        "stopOrderType": "STP",
        "stopPrice": 9.96,
        "stopBid": 9.98,
        "stopAsk": 10.0,
    }
    ex = setup(tmp_path, [arrival, stop])
    rows = {
        r["order"]: r
        for r in markout.measure(
            markout.load([DAY], ex), markout.MidBook(markout.quote_dirs(str(tmp_path)))
        )
    }
    assert (rows["a"]["mid0"], rows["a"]["mid0_source"]) == (10.01, "arrival")
    assert (rows["s"]["mid0"], rows["s"]["mid0_source"]) == (9.99, "stop")
    assert round(rows["s"]["paid"], 6) == round(
        (9.99 - 9.95) / 9.99 * 1e4, 6
    )  # sold 4 c under the mid
    assert round(rows["s"]["drift"][5], 6) == round(-(10.04 - 9.99) / 9.99 * 1e4, 6)


def test_reads_top_trade_rates_bars_when_markout_has_none_and_skips_excluded_fills(tmp_path):
    write_quotes(tmp_path, "ttr_5s", "AAA", [("09:59:55", 9.99, 10.01), ("10:00:05", 10.0, 10.02)])
    write_quotes(tmp_path, "markout_5s", "AAA", [("10:00:05", 10.1, 10.12)])  # first folder wins
    ex = setup(
        tmp_path,
        [fill("b", "BOT", 10.01, "10:00:01"), fill("e2e", "BOT", 10.0, "10:00:01")],
        ["e2e"],
    )
    rows = markout.measure(
        markout.load([DAY], ex), markout.MidBook(markout.quote_dirs(str(tmp_path)))
    )
    assert [r["order"] for r in rows] == ["b"]
    assert rows[0]["mid0"] == 10.0  # from ttr_5s: markout_5s has no 09:59:55 bar
    assert round(rows[0]["mk"][5], 6) == round((10.11 - 10.01) / 10.01 * 1e4, 6)


def test_fetch_asks_only_for_orders_not_yet_covered_in_one_hour_requests(tmp_path):
    write_quotes(
        tmp_path,
        "ttr_5s",
        "AAA",
        [(f"10:{m:02d}:{s:02d}", 9.99, 10.01) for m in range(0, 17) for s in range(0, 60, 5)],
    )
    ex = setup(
        tmp_path,
        [
            fill("a", "BOT", 10.0, "10:00:00"),  # covered: 10:00:00 .. 10:15:00
            fill("b", "BOT", 20.0, "10:00:00", symbol="BBB"),
            fill("c", "SLD", 20.0, "10:10:00", symbol="BBB", perm="c"),  # merges with b's window
            fill("d", "SLD", 20.0, "13:00:00", symbol="BBB", perm="d"),  # its own window
        ],
    )
    rows = markout.load([DAY], ex)
    wins = markout.fetch_windows(rows, markout.MidBook(markout.quote_dirs(str(tmp_path))))
    assert list(wins) == [(DAY, "BBB")]
    (a1, b1), (a2, _b2) = wins[(DAY, "BBB")]
    assert (a1.strftime("%H:%M:%S"), b1.strftime("%H:%M:%S")) == ("09:59:30", "10:25:05")
    assert a2.strftime("%H:%M:%S") == "12:59:30" and a1.tzinfo is not None
    reqs = markout.fetch_requests(wins)
    assert [(r[1], r[2].strftime("%H:%M:%S")) for r in reqs] == [
        ("BBB", "10:25:05"),
        ("BBB", "13:15:05"),
    ]
    assert (
        markout.fetch([DAY], "http://unused", ex, str(tmp_path), dry=True, say=lambda s: None) == 2
    )
    assert datetime.fromtimestamp(ts("10:00:00"), NY).hour == 10


def _row(day, value, session="RTH", leg="open", owner="algo:x"):
    t = datetime.fromisoformat(f"{day}T10:00:00-05:00").timestamp()
    mk = dict.fromkeys(markout.HORIZONS) | {5: value}
    return {
        "owner": owner,
        "leg": leg,
        "session": session,
        "side": 1,
        "t": t,
        "mk": mk,
        "drift": dict(mk),
        "mid0_source": "arrival",
        "paid": 1.0,
    }


def test_the_t_is_over_days_not_orders():
    """30 orders on 3 days whose day means are +10, +10, -5 (each day's orders nearly equal): a t
    over the 30 orders would read ~4; over the 3 days it is 1.0, since the days are the evidence."""
    pairs = []
    for day, base in (("2026-12-01", 10.0), ("2026-12-02", 10.0), ("2026-12-03", -5.0)):
        pairs += [(day, base + 0.01 * i) for i in range(10)]
    mean, t, days = markout._stats(pairs)
    assert days == 3 and round(mean, 3) == round(5.045, 3)
    assert abs(t - 1.0) < 0.02  # (+5.0) / (8.66 / sqrt 3), orders' small spread aside
    assert markout._stats(pairs[:10] + pairs[20:])[1] is None  # 2 days (+10, -5): no t
    rows = [_row(d, v) for d, v in pairs]
    text = markout.report(rows)
    assert "+5.0(+1.0)[30/3d]" in text


def test_sessions_are_never_pooled_and_small_cells_show_no_mean():
    rows = [_row("2026-12-01", 1.0) for _ in range(12)]
    rows += [_row("2026-12-01", -40.0, session="EXT") for _ in range(9)]
    text = markout.report(rows)
    markout_table = text.split("\n\n")[0].splitlines()  # the first table: markouts
    lines = {line.split()[2]: line for line in markout_table if line.startswith("x open ")}
    assert set(lines) == {"RTH", "EXT"}
    assert "+1.0(n/a)[12/1d]" in lines["RTH"]  # one day: a mean, no t
    assert "[9]" in lines["EXT"] and "-40.0" not in lines["EXT"]  # under MIN_N: no mean
    assert markout.MIN_N == 10


def test_the_cell_mean_is_the_mean_of_daily_means_like_its_t():
    """A busy losing day and two quiet winning days: the order-weighted mean is negative while the
    day-level t is positive. The cell shows the mean of the daily means (+3.3), the quantity its t
    tests, so the two never disagree in sign."""
    pairs = [("2026-12-01", -10.0 + 0.1 * i) for i in range(20)]
    pairs += [("2026-12-02", 10.0), ("2026-12-02", 10.2), ("2026-12-03", 9.9), ("2026-12-03", 10.1)]
    mean, t, days = markout._stats(pairs)
    assert days == 3
    order_mean = sum(v for _, v in pairs) / len(pairs)
    assert order_mean < 0 < mean and t > 0
    assert round(mean, 2) == round((-9.05 + 10.1 + 10.0) / 3, 2)


def test_a_stop_quote_execq_rejects_is_not_the_mid_a_stop_paid_against(tmp_path):
    """A quote streaming at the stop whose mid is more than 0.5% from the fill (older than the move) or
    stale is the one execq doesn't use: mid0 falls back to the bar before, never books the move as cost."""
    write_quotes(tmp_path, "markout_5s", "AAA", [("09:59:55", 9.96, 9.98), ("10:00:05", 9.9, 9.92)])
    stop = {"stopOrderType": "STP", "stopPrice": 9.96}
    off = fill("o", "SLD", 9.95, "10:00:02", pnl=-5.0) | stop | {"stopBid": 10.2, "stopAsk": 10.22}
    stale = (
        fill("st", "SLD", 9.95, "10:00:03", pnl=-5.0)
        | stop
        | {
            "stopBid": 9.98,
            "stopAsk": 10.0,
            "stopQuoteAgeS": 120.0,
        }
    )
    ex = setup(tmp_path, [off, stale])
    rows = {
        r["order"]: r
        for r in markout.measure(
            markout.load([DAY], ex), markout.MidBook(markout.quote_dirs(str(tmp_path)))
        )
    }
    for order in ("o", "st"):
        assert (rows[order]["mid0"], rows[order]["mid0_source"]) == (9.97, "bar_before"), order
    assert round(rows["o"]["paid"], 6) == round((9.97 - 9.95) / 9.97 * 1e4, 6)  # not ~270 bp


def test_a_stop_filled_close_is_its_own_group(tmp_path):
    """An order a stop filled (stopOrderType on a fill) is grouped apart from the same owner's other
    closes: a stop fires into a move, so pooling it with chosen exits mixes two questions."""
    write_quotes(
        tmp_path, "markout_5s", "AAA", [("09:59:55", 9.98, 10.0), ("10:00:05", 10.0, 10.02)]
    )
    chosen = fill("c", "SLD", 10.0, "10:00:01", pnl=2.0)
    stopped = fill("s", "SLD", 9.95, "10:00:02", pnl=-5.0) | {
        "stopOrderType": "STP",
        "stopPrice": 9.96,
    }
    ex = setup(tmp_path, [chosen, stopped])
    rows = markout.load([DAY], ex)
    groups = {r["order"]: markout._group(r) for r in rows}
    assert groups == {"c": "x close RTH", "s": "x close stop RTH"}
