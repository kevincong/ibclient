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


def _summary(real, sim, real_pnl, sim_pnl, matched=0):
    return {
        "real_trades": real, "sim_trades": sim, "matched": matched,
        "real_only": real - matched, "sim_only": sim - matched,
        "real_pnl": real_pnl, "sim_pnl": sim_pnl, "matched_pnl_gap": 0.0,
    }  # fmt: skip


def test_tally_keeps_one_row_per_algo_day_and_sums_them(tmp_path):
    path = str(tmp_path / "results" / "reconcile_tally.csv")
    assert reconcile.format_totals(reconcile.totals(path, "orb")) == "tally: no days yet"
    reconcile.record(path, "orb", "2026-11-20", _summary(5, 4, -21.29, -59.07, 2), 0, "env.X=1")
    reconcile.record(path, "orb", "2026-11-19", _summary(1, 1, -10.60, -10.80, 1), 0, "")
    reconcile.record(path, "vwap_reversion", "2026-11-20", _summary(2, 2, 5.0, 4.0), 1, "")
    # A re-run of a day replaces its row rather than counting it twice.
    reconcile.record(path, "orb", "2026-11-20", _summary(5, 4, -21.29, -59.07, 2), 0, "env.X=1")
    rows = reconcile.read_tally(path)
    assert [(r["algo"], r["day"]) for r in rows] == [
        ("orb", "2026-11-19"), ("orb", "2026-11-20"), ("vwap_reversion", "2026-11-20"),
    ]  # fmt: skip
    assert rows[1]["overrides"] == "env.X=1" and rows[2]["still_open"] == "1"
    t = reconcile.totals(path, "orb")
    assert t["days"] == 2 and t["real_trades"] == 6 and t["sim_trades"] == 5
    assert t["real_pnl"] == pytest.approx(-31.89) and t["sim_pnl"] == pytest.approx(-69.87)
    assert t["matched"] == 3 and t["real_only"] == 3 and t["sim_only"] == 2
    assert "tally over 2 day(s): real 6 trades -31.89" in reconcile.format_totals(t)
    # from an expectation's `since`: only that day on
    t = reconcile.totals(path, "orb", since="2026-11-20")
    assert t["days"] == 1 and t["real_trades"] == 5 and t["real_pnl"] == pytest.approx(-21.29)


def _totals(days, real, real_pnl, sim, sim_pnl):
    return {"days": days, "real_trades": real, "real_pnl": real_pnl,
            "sim_trades": sim, "sim_pnl": sim_pnl}  # fmt: skip


def test_check_waits_for_enough_trades_and_flags_what_leaves_the_band():
    exp = reconcile.Expectation(-2.0, 11.0, (1.0, 4.0), 25.0, 40, source="20 symbols")  # ORB's then
    # The ORB tally after 11-19 and 11-20: too early to judge the mean, gap is noise.
    lines = reconcile.check(_totals(2, 6, -31.89, 5, -69.87), [], exp)
    assert [s for s, _ in lines] == ["WAIT", "WAIT", "OK"]
    assert "real net per trade at Fixed fees -5.32 over 6 trades, band -10.98..+6.98" in lines[0][1]
    assert "P&L sim - real -37.98 over 11 trades, noise +/-51.59" in lines[2][1]
    # 40 trades over 20 days losing $8 each is outside; so is a $30 single loss.
    today = [{"symbol": "AAA", "pnl": -30.0}, {"symbol": "BBB", "pnl": 4.0}]
    lines = reconcile.check(_totals(20, 40, -320.0, 40, -330.0), today, exp)
    assert [s for s, _ in lines] == ["OUTSIDE", "OK", "OK", "OUTSIDE"]
    assert lines[3][1].endswith("AAA -30.00, limit -25: check its stop and size")
    # A simulator far kinder than the real fills is a fill-model question.
    lines = reconcile.check(_totals(20, 40, -80.0, 40, +100.0), [], exp)
    assert lines[2] == ("OUTSIDE", "P&L sim - real +180.00 over 80 trades, "
                        "noise +/-139.14: +0.00 from the number of trades (real 40, sim 40), "
                        "+180.00 from the net per trade: check the fill model")  # fmt: skip
    assert "orb, nine symbols" in reconcile.format_check("orb", lines)


def test_check_says_when_the_gap_is_the_number_of_trades_not_the_fills():
    """ttr's tally on 2026-12-21: +355 between 534 real and 428 simulated trades that each lost about
    the same. Still OUTSIDE (the rule is pre-registered), but the fills aren't what to look at first."""
    exp = reconcile.Expectation(-2.5, 8.0, (10, 60), 25.0, 40)  # ttr's then, with shorts
    lines = reconcile.check(_totals(14, 534, -1255.81, 428, -900.58), [], exp)
    status, line = lines[2]
    assert status == "OUTSIDE"
    assert "+236.16 from the number of trades (real 534, sim 428)" in line
    assert "+119.07 from the net per trade" in line
    assert line.endswith(
        "check why the two trade a different number of times, before the fill model"
    )
    # The shares always add up to the gap; a side that never traded leaves only the count.
    count, per_trade = reconcile.split_gap(534, -1255.81, 428, -900.58)
    assert count + per_trade == pytest.approx(-900.58 + 1255.81)
    assert reconcile.split_gap(12, -30.0, 0, 0.0) == (30.0, 0.0)
    assert reconcile.split_gap(0, 0.0, 12, -30.0) == (-30.0, 0.0)


def test_trades_file_keeps_each_side_and_measures_entry_gaps(tmp_path):
    """11-23's ORB trades: real entries worse than the sim by 0.063% (AAPL)
    and 0.322% (BA). A re-run replaces the day; an unmatched side is blank."""
    path = reconcile.trades_path(str(tmp_path / "results" / "reconcile_tally.csv"))
    assert path.endswith("results/reconcile_trades.csv")
    assert reconcile.format_gaps([]) == "entry gap real - sim: no matched trades yet"

    def side(symbol, t_in, p_in, pnl, t_out=None, p_out=None):
        return {"symbol": symbol, "side": "long", "entry_time": t_in, "entry_price": p_in,
                "exit_time": t_out, "exit_price": p_out, "pnl": pnl}  # fmt: skip

    rows = [
        {"real": side("AAPL", "10:21:32", 350.23, -12.71, "11:40:25", 347.56),
         "sim": side("AAPL", "10:21:50", 350.01, -2.12, "10:53:45", 349.98)},
        {"real": side("BA", "10:55:55", 162.14, -2.74), "sim": side("BA", "10:55:30", 161.62, 0.94)},
        {"real": None, "sim": side("MU", "10:40:00", 90.0, -3.0)},
    ]  # fmt: skip
    reconcile.record_trades(path, "orb", "2026-11-23", rows)
    reconcile.record_trades(path, "orb", "2026-11-23", rows)  # a re-run
    reconcile.record_trades(path, "vwap_reversion", "2026-11-23", rows[:1])
    stored = reconcile.read_tally(path)
    assert len(stored) == 4
    mu = next(r for r in stored if r["symbol"] == "MU")
    assert mu["real_entry_price"] == "" and mu["sim_entry_price"] == "90.0"
    assert next(r for r in stored if r["symbol"] == "BA")["real_exit_time"] == ""
    gaps = reconcile.entry_gaps(path, "orb")
    assert gaps == pytest.approx([0.0629, 0.3217], abs=1e-4)
    assert reconcile.format_gaps(gaps).startswith(
        "entry gap real - sim over 2 matched trades: mean +0.192% (sd 0.183%, t +1.5"
    )


def test_reconcile_command_records_the_day_in_the_tally(tmp_path):
    import json
    import os
    import subprocess
    import sys
    from datetime import date

    from backtest import fetch
    from backtest.data import DataStore

    store = DataStore(str(tmp_path / "data"))
    fetch.generate(store, ["AAA"], 1, date(2026, 12, 29), seed=3, say=lambda _: None)
    fills = tmp_path / "fills.json"
    fills.write_text(json.dumps([]))  # a day the algo didn't trade
    tally = tmp_path / "tally.csv"
    cmd = [sys.executable, "-m", "backtest", "reconcile", "orb", "--date", "2026-12-29"]
    cmd += ["--data", store.root, "--executions", str(fills), "--tally", str(tally)]
    cmd += ["--set", "env.ORB_SYMBOLS=AAA"]
    backend = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run(cmd, cwd=backend, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert "tally over 1 day(s): real 0 trades" in out.stdout
    assert "expectation (orb" in out.stdout  # nothing traded: only the trades-per-day line
    assert "WAIT    real trades per day 0.0 over 1 day(s)" in out.stdout
    (row,) = reconcile.read_tally(str(tally))
    assert row["day"] == "2026-12-29" and row["overrides"] == "env.ORB_SYMBOLS=AAA"
    assert "pinned configuration" not in out.stdout  # --set named it
    assert "entry gap real - sim: no matched trades yet" in out.stdout
    assert "entry gap split: no matched trade has the sim quote" in out.stdout
    assert os.path.exists(tmp_path / "reconcile_trades.csv")


def test_pinned_run_env_becomes_the_default_overrides():
    """A dashboard-started ORB ran the registry's symbols: reconcile
    simulates those unless --set names its own."""
    from app.services.algo_service import ORB_FORWARD_TEST_SYMBOLS

    added, symbols = reconcile.pinned_overrides("orb", None)
    assert added == [f"env.ORB_SYMBOLS={ORB_FORWARD_TEST_SYMBOLS}"]
    assert len(symbols) == 9 and symbols[0] == "TSLA"
    assert reconcile.pinned_overrides("orb", ["env.ORB_SYMBOLS=AAA", "sim.edge=0"]) == ([], [])
    assert reconcile.pinned_overrides("option_regime", None) == ([], [])  # nothing pinned
    _, pairs = reconcile.pinned_overrides("pairs_stat_arb", None)
    assert pairs == ["XLK", "VUG", "EWA", "EWC"]  # legs, not "XLK:VUG"


def test_entry_gap_splits_into_timing_and_fill(tmp_path):
    """11-23: BA's real entry was 0.32% worse, but the sim's own ask at the
    real entry second was 162.10 (it had entered 25 s earlier, lower): almost
    all timing. AAPL's sim ask at the real second equals its sim fill: all fill."""
    path = str(tmp_path / "reconcile_trades.csv")
    asks = {"AAPL": 350.01, "BA": 162.10}

    def side(symbol, t_in, p_in):
        return {"symbol": symbol, "side": "long", "entry_time": t_in, "entry_price": p_in,
                "exit_time": None, "exit_price": None, "pnl": 0.0}  # fmt: skip

    rows = [
        {"real": side("AAPL", "2026-11-23T15:21:32+00:00", 350.23),
         "sim": side("AAPL", "2026-11-23T15:21:50+00:00", 350.01)},
        {"real": side("BA", "2026-11-23T15:55:55+00:00", 162.14),
         "sim": side("BA", "2026-11-23T15:55:30+00:00", 161.62)},
        {"real": None, "sim": side("MU", "2026-11-23T15:40:00+00:00", 90.0)},
    ]  # fmt: skip
    seen = []

    def quote_at(symbol, side_, when):
        seen.append((symbol, side_, when.isoformat()))
        return asks[symbol]

    assert reconcile.format_gap_parts([]).startswith("entry gap split: no matched trade")
    reconcile.record_trades(path, "orb", "2026-11-23", rows, quote_at)
    assert seen == [
        ("AAPL", "long", "2026-11-23T15:21:32+00:00"),
        ("BA", "long", "2026-11-23T15:55:55+00:00"),
    ]  # only matched trades, at the real entry second
    (aapl_t, aapl_f), (ba_t, ba_f) = reconcile.entry_gap_parts(path, "orb")
    assert (aapl_t, aapl_f) == pytest.approx((0.0, 0.0629), abs=1e-4)
    assert (ba_t, ba_f) == pytest.approx((0.2970, 0.0247), abs=1e-4)
    assert reconcile.format_gap_parts([(aapl_t, aapl_f), (ba_t, ba_f)]).startswith(
        "entry gap split over 2 trade(s): timing +0.148% (t +1.0) (sim entered at another "
        "moment), fill +0.044% (t +2.3)"
    )


def test_reconcile_leaves_out_the_listed_e2e_test_fills(tmp_path):
    import json

    from backtest import scorecard

    (tmp_path / "excluded.json").write_text(json.dumps([{"execId": "t1", "reason": "e2e"}]))
    fills = [{"execId": "t1", "orderRef": "algo:orb"}, {"execId": "r1", "orderRef": "algo:orb"}]
    kept, dropped = scorecard.drop_excluded(fills, str(tmp_path))
    assert [e["execId"] for e in kept] == ["r1"] and dropped == 1
    assert scorecard.drop_excluded(fills, str(tmp_path / "none")) == (
        fills,
        0,
    )  # no file: all count


def _fx_fill(t, side, shares, price, commission, oid):
    return {"execId": f"E{oid}", "time": f"2026-11-30T10:0{t}:00-05:00", "symbol": "AAA",
            "side": side, "shares": shares, "price": price, "commission": commission,
            "orderId": oid, "orderRef": "algo:x"}  # fmt: skip


def test_a_tiered_round_trip_is_also_priced_at_fixed_fees():
    # 50 shares $30.00 -> $30.10 on Tiered: IB charged $0.51 + $0.54 (incl. the SEC fee)
    fills = [_fx_fill(1, "BOT", 50, 30.00, 0.51, 1), _fx_fill(2, "SLD", 50, 30.10, 0.54, 2)]
    [t], _ = reconcile.round_trips(fills, "algo:x")
    assert t["pnl"] == pytest.approx(5.00 - 1.05) and t["fees"] == pytest.approx(1.05)
    sec = 20.6e-6 * 50 * 30.10
    assert t["fees_fixed"] == pytest.approx(2.0 + sec, abs=0.005)
    assert t["pnl_fixed"] == pytest.approx(5.00 - 2.0 - sec, abs=0.005)


def test_a_fixed_day_reprices_to_what_ib_charged():
    sec = round(20.6e-6 * 50 * 30.10, 4)
    fills = [_fx_fill(1, "BOT", 50, 30.00, 1.0, 1), _fx_fill(2, "SLD", 50, 30.10, 1.0 + sec, 2)]
    [t], _ = reconcile.round_trips(fills, "algo:x")
    assert t["pnl_fixed"] == pytest.approx(t["pnl"], abs=0.01)


def test_the_expectation_is_judged_at_fixed_fees_and_shows_what_was_charged():
    exp = reconcile.EXPECTATIONS["top_trade_rate"]  # -2.5 a trade, sd 8, from 40 trades
    # Tiered saves $1.20 a trade: as charged -1.30 looks better than the band's centre,
    # at Fixed it is -2.50, exactly the expectation
    t = {**_totals(10, 40, -52.0, None, 0.0), "real_pnl_fixed": -100.0}
    status, line = reconcile.check(t, [], exp)[0]
    assert status == "OK"
    assert line.startswith("real net per trade at Fixed fees -2.50 (as charged -1.30) over 40")


def test_sim_vs_real_compares_like_with_like_fees(tmp_path):
    real = {"symbol": "AAA", "side": "long", "pnl": 3.95, "pnl_fixed": 2.97}
    sim = {"symbol": "AAA", "side": "long", "pnl": 2.97}
    rows = [{"real": real, "sim": sim}]
    fixed = reconcile.summarize(rows, sim_plan="fixed")
    assert fixed["matched_pnl_gap"] == 0.0 and fixed["real_pnl_vs_sim"] == 2.97
    assert fixed["real_pnl"] == 3.95 and fixed["real_pnl_fixed"] == 2.97
    tiered = reconcile.summarize(rows, sim_plan="tiered")
    assert tiered["matched_pnl_gap"] == pytest.approx(2.97 - 3.95)
    # a tally written before these columns existed (Fixed days) sums as its real P&L
    path = tmp_path / "tally.csv"
    old = {k: 0 for k in reconcile.TALLY_FIELDS[:10]} | {
        "algo": "x",
        "day": "2026-11-24",
        "real_pnl": -4.0,
    }
    with open(path, "w", newline="") as f:
        import csv

        w = csv.DictWriter(f, list(old))
        w.writeheader()
        w.writerow(old)
    reconcile.record(str(path), "x", "2026-11-30", fixed, 0, "")
    t = reconcile.totals(str(path), "x")
    assert t["real_pnl"] == pytest.approx(-0.05) and t["real_pnl_fixed"] == pytest.approx(-1.03)
    assert t["real_pnl_vs_sim"] == pytest.approx(-1.03)


def test_ttr_and_soxl_trade_count_bands_flag_a_stuck_or_runaway_algo_not_their_design():
    """ttr buys 6-29 times a day (its real longs 11-24..12-24) and soxl at most once; the
    bands still catch an algo that stopped trading or runs away."""

    def per_day(key, trades, days=5):
        lines = reconcile.check(
            _totals(days, trades, -2.5 * trades, 0, 0.0), [], reconcile.EXPECTATIONS[key]
        )
        return next(status for status, line in lines if line.startswith("real trades per day"))

    assert per_day("top_trade_rate", 88) == "OK"  # 17.6 a day, the average of its longs
    assert per_day("top_trade_rate", 35) == "OUTSIDE"  # 7 a day: stuck
    assert per_day("top_trade_rate", 200) == "OUTSIDE"  # 40 a day: runaway
    assert per_day("soxl_soxs", 1) == "OK"  # about one in eight days
    assert per_day("soxl_soxs", 15) == "OUTSIDE"  # 3 a day: the old rule


def test_a_fixed_billed_round_trip_is_also_priced_at_tiered_from_its_liquidity():
    """The paper account may bill Fixed while the live one is on Tiered: each order is
    re-priced at Tiered from its fills' liquidity flags (an add earns the rebate)."""
    from app.core import costs

    sec = round(20.6e-6 * 200 * 30.10, 4)
    buy = [
        {**_fx_fill(1, "BOT", 120, 30.00, 0.6, 1), "execId": "a", "liquidity": "add"},
        {**_fx_fill(1, "BOT", 80, 30.00, 0.4, 1), "execId": "b", "liquidity": "remove"},
    ]
    sell = [{**_fx_fill(2, "SLD", 200, 30.10, 1.0 + sec, 2), "liquidity": "remove"}]
    [t], _ = reconcile.round_trips(buy + sell, "algo:x")
    tiered = costs.order_cost(buy, plan="tiered") + costs.order_cost(sell, plan="tiered")
    assert t["fees_tiered"] == pytest.approx(tiered, abs=0.005)
    assert t["pnl_tiered"] == pytest.approx(20.0 - tiered, abs=0.005)
    assert t["pnl_fixed"] == pytest.approx(t["pnl"], abs=0.01)  # billed Fixed


def test_each_expectation_is_written_for_the_pinned_run_env():
    """A forward test's expectation holds for one configuration: order flow moved from XLF to SOXX
    on 11-26 (#140) and its check pooled both symbols against XLF's band until 12-04. Changing an
    algo's pinned run_env now fails here until its expectation is re-set (new ``since``) or the
    fingerprint is updated with a comment saying why the old one still holds."""
    from app.services.algo_service import ALGOS

    by_key = {a["key"]: a for a in ALGOS}
    stale = {
        key: reconcile.env_fingerprint(by_key[key].get("run_env"))
        for key, exp in reconcile.EXPECTATIONS.items()
        if exp.run_env != reconcile.env_fingerprint(by_key[key].get("run_env"))
    }
    assert not stale, f"run_env changed since the expectation was written (now {stale})"


def test_env_fingerprint_ignores_key_order_and_sees_values():
    a = reconcile.env_fingerprint({"OFI_SYMBOLS": "XLF", "OFI_RECORD_BOOKS": "1"})
    assert a == reconcile.env_fingerprint({"OFI_RECORD_BOOKS": "1", "OFI_SYMBOLS": "XLF"})
    assert a != reconcile.env_fingerprint({"OFI_SYMBOLS": "SOXX", "OFI_RECORD_BOOKS": "1"})
    assert reconcile.env_fingerprint(None) == reconcile.env_fingerprint({})
