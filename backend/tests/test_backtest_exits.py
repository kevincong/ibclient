"""top_trade_rate exits on 5-second bars (backtest/exits.py): real stops from
the run logs, clipped prints, the cost-line ladder, the 1-min fallback, fetch
windows. Everything in a temp folder; never the real algo logs."""

import csv
import os

import pytest
from backtest import columnar, exits

DAY = "2026-11-25"
JOURNAL_FIELDS = [
    "date", "symbol", "side", "entry_time", "exit_time", "minutes_held", "reason", "shares",
    "entry_price", "exit_price", "stop_pct", "risk_usd", "net_pnl", "commission", "pnl_source",
    "r_multiple", "mfe_r", "mae_r", "scaled_out", "trailed", "imbalance", "imbalance_last",
    "vol30_pct", "spread_pct", "category", "session",
]  # fmt: skip


def write_csv(path, header, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def write_bars(path, header, rows):
    """Bars are stored as Parquet (the readers read nothing else)."""
    write_csv(path, header, rows)
    columnar.convert_in_place(path)


def append_bar(path, row):
    rows = list(columnar.dict_rows(path))
    rows.append(dict(zip(BAR_FIELDS, row, strict=True)))
    columnar.write_rows(path, BAR_FIELDS, rows)


BAR_FIELDS = ["date", "open", "high", "low", "close", "volume"]


def bars5(path, start_hms, prices, spread=0.02, day=DAY):
    """5-s TRADES bars at `prices` (o=h=l=c) and BID_ASK bars around them."""
    h, m, s = map(int, start_hms.split(":"))
    t0 = h * 3600 + m * 60 + s
    trades, quotes = [], []
    for i, p in enumerate(prices):
        t = t0 + 5 * i
        ts = f"{day} {t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}-05:00"
        o, hi, lo, c = p if isinstance(p, tuple) else (p, p, p, p)
        trades.append([ts, o, hi, lo, c, 100])
        quotes.append(
            [
                ts,
                c - spread / 2,
                max(hi, c) + spread / 2,
                min(lo, c) - spread / 2,
                c + spread / 2,
                -1,
            ]
        )
    write_bars(path + "_trades.csv", BAR_FIELDS, trades)
    write_bars(path + "_bid_ask.csv", BAR_FIELDS, quotes)


@pytest.fixture
def world(tmp_path):
    logs, five, minute = tmp_path / "logs", tmp_path / "5s", tmp_path / "min"
    os.makedirs(logs)
    trade = dict.fromkeys(JOURNAL_FIELDS, "")
    trade.update(
        date=DAY, symbol="AAA", side="long", entry_time="10:00:00", exit_time="10:05:00",
        reason="stop", shares="100", entry_price="100.00", stop_pct="1.0", risk_usd="100",
        commission="2.0", r_multiple="-1.0",
    )  # fmt: skip
    write_csv(
        logs / "top_trade_rate_journal.csv", JOURNAL_FIELDS, [[trade[k] for k in JOURNAL_FIELDS]]
    )
    # the real stop is priced off the entry limit (99.05, not fill - R = 99.00)
    (logs / "top_trade_rate_20261124_084002.log").write_text(
        "[23:59:00] algo running\n"
        "[10:00:00] [AAA] filled long 100 @ 100.00 | vol-scaled stop @ 99.05 (0.95%) | broker exits: "
        "take 0 @ 100.53, stop -> trail from 100.10 at 100.53\n"
    )
    return {"logs": str(logs), "five": str(five), "minute": str(minute), "trade": trade}


def _run(world, ladder):
    out = exits.run(
        [DAY], ladder, world["logs"], five_sec_dir=world["five"], minute_dir=world["minute"]
    )
    assert len(out) == 1
    return out[0]


def test_logged_orders_parse_the_real_prices_across_midnight(world):
    orders = exits.logged_orders(world["logs"])
    assert orders[(DAY, "AAA", "10:00:00")] == {"stop": 99.05, "start": 100.10, "trigger": 100.53}


def test_the_shipped_exit_stops_at_the_logged_stop_not_fill_minus_r(world):
    # the 10:00:15 bar trades down to 99.04 from 99.5: through the logged 99.05 (fill - R = 99.00)
    bars5(
        os.path.join(world["five"], DAY, "AAA"),
        "10:00:00",
        [100.0, 99.8, 99.5, (99.5, 99.5, 99.04, 99.04), 98.9],
    )
    x = _run(world, exits.Ladder(exact=True))
    assert x["why"] == "stop" and x["exit_time"] == f"{DAY} 10:00:15"
    assert x["net"] == pytest.approx(
        (99.05 - 0.01 - 100.0) * 100 - 2.0
    )  # at the stop, less the half spread


def test_a_bad_print_outside_the_quote_does_not_trigger_the_stop(world):
    path = os.path.join(world["five"], DAY, "AAA")
    bars5(path, "10:00:00", [100.0, 99.8, 99.8])
    # a trade print at 95 inside a 99.79-99.81 market
    append_bar(path + "_trades.csv", [f"{DAY} 10:00:15-05:00", 99.8, 99.8, 95.0, 99.8, 100])
    append_bar(path + "_bid_ask.csv", [f"{DAY} 10:00:15-05:00", 99.79, 99.81, 99.79, 99.81, -1])
    assert _run(world, exits.Ladder(exact=True))["why"] == "eod"


def test_the_cost_line_ladder_keeps_a_mini_gain_the_shipped_exit_gives_back(world):
    """Up to +0.4 R (above entry + all costs but short of the shipped +0.5 R trigger),
    then down through the stop: the shipped exit loses 1 R, the ladder exits at the
    cost line."""
    bars5(
        os.path.join(world["five"], DAY, "AAA"),
        "10:00:00",
        [100.0, 100.2, 100.4, (100.1, 100.1, 100.0, 100.0), 99.6, 99.0],
    )
    shipped = _run(world, exits.Ladder())
    ladder = _run(world, exits.Ladder.parse("be=0.05"))
    assert shipped["above"] and shipped["net"] < -90
    assert (
        ladder["above"] and ladder["why"] == "stop" and ladder["net"] > 0
    )  # ~break-even after costs
    assert exits.score([shipped])["give_back"] == 1.0


def test_the_path_falls_back_to_minute_bars_where_5s_data_ends(world):
    bars5(os.path.join(world["five"], DAY, "AAA"), "10:00:00", [100.0, 100.0])
    write_bars(
        os.path.join(world["minute"], "1min", "AAA.csv"),
        ["date", "open", "high", "low", "close", "volume"],
        [
            [f"{DAY} 10:00:00-05:00", 100, 100, 100, 100, 1],
            [f"{DAY} 10:01:00-05:00", 99.5, 99.5, 98.0, 98.5, 1],
        ],
    )
    path = exits.day_path("AAA", DAY, world["five"], world["minute"])
    assert [b.ts[11:] for b in path] == [
        "10:00:00",
        "10:00:05",
        "10:01:00",
    ]  # 10:00 minute covered by 5 s
    assert _run(world, exits.Ladder(exact=True))["exit_time"] == f"{DAY} 10:01:00"


def test_fetch_windows_merge_per_symbol_day_and_cap_at_the_close(world):
    rows = []
    for entry, exit_ in (
        ("10:00:00", "10:20:00"),
        ("10:50:00", "11:00:00"),
        ("15:30:00", "15:50:00"),
    ):
        t = dict(world["trade"], entry_time=entry, exit_time=exit_)
        rows.append([t[k] for k in JOURNAL_FIELDS])
    write_csv(os.path.join(world["logs"], "top_trade_rate_journal.csv"), JOURNAL_FIELDS, rows)
    (a, b), (_c, d) = exits.fetch_windows([DAY], world["logs"])[(DAY, "AAA")]
    assert (a.time().isoformat(), b.time().isoformat()) == (
        "10:00:00",
        "12:00:00",
    )  # 10:20+60 joins 10:50
    assert d.time().isoformat() == "15:56:00"  # capped at the close
    reqs = exits.fetch_requests(exits.fetch_windows([DAY], world["logs"]))
    assert len(reqs) == 2 * (2 + 1)  # two 1-hour pages + one, both bar types


def test_an_early_close_ends_the_day_at_12_55(world):
    """2026-11-27 closed at 13:00: the algo was flat at 12:55, and no bar after that is the trade's."""
    day = "2026-11-27"
    t = dict(world["trade"], date=day, entry_time="12:50:00", exit_time="12:55:08", reason="eod")
    write_csv(
        os.path.join(world["logs"], "top_trade_rate_journal.csv"),
        JOURNAL_FIELDS,
        [[t[k] for k in JOURNAL_FIELDS]],
    )
    (window,) = exits.fetch_windows([day], world["logs"])[(day, "AAA")]
    assert [x.time().isoformat() for x in window] == ["12:50:00", "12:56:00"]
    # 100.00 for six minutes, then an after-hours fall through the stop
    prices = [100.0] * 72 + [95.0] * 12
    bars5(os.path.join(world["five"], day, "AAA"), "12:50:00", prices, day=day)
    (x,) = exits.run(
        [day], exits.Ladder(), world["logs"], five_sec_dir=world["five"], minute_dir=world["minute"]
    )
    assert x["why"] == "eod" and x["exit_time"] == f"{day} 12:55:55"
    assert x["net"] == pytest.approx(-0.01 * 100 - 2.0)  # out at the touch, both commissions


def test_ladder_parse():
    lad = exits.Ladder.parse("be=0.05,lock=0.5:0.25,trail=1.5,w=0.5")
    assert (lad.be_at, lad.be_from_cost, lad.locks, lad.trail_at, lad.first_w) == (
        0.05,
        True,
        ((0.5, 0.25),),
        1.5,
        0.5,
    )
    assert not exits.Ladder.parse("be_entry=0.5").be_from_cost
    with pytest.raises(ValueError):
        exits.Ladder.parse("nope=1")


def _short_world(tmp_path, day):
    """A short at 100.00 sized for 1% (limit 100.00, stop 101.00) whose IB stop converts a tick past the
    all-cost line (XS1: 'at 99.95'), not at +0.5 R (99.50): the trigger no longer gives R."""
    logs = tmp_path / "logs"
    os.makedirs(logs)
    trade = dict.fromkeys(JOURNAL_FIELDS, "")
    trade.update(
        date=day, symbol="BBB", side="short", entry_time="10:00:00", exit_time="10:10:00",
        reason="time", shares="100", entry_price="100.00", stop_pct="1.0", risk_usd="100",
        commission="2.0", r_multiple="-0.3",
    )  # fmt: skip
    write_csv(
        logs / "top_trade_rate_journal.csv", JOURNAL_FIELDS, [[trade[k] for k in JOURNAL_FIELDS]]
    )
    stamp = day.replace("-", "")
    (logs / f"top_trade_rate_{stamp}_084002.log").write_text(
        "[10:00:00] [BBB] filled short 100 @ 100.00 | vol-scaled stop @ 101.00 (1.00%) | broker exits: "
        "take 0 @ 99.50, stop -> trail from 99.96 at 99.95\n"
    )
    dirs = {"five_sec_dir": str(tmp_path / "5s"), "minute_dir": str(tmp_path / "min")}
    return str(logs), dirs


def test_an_xs1_short_is_sized_by_its_stop_distance_not_its_trigger(tmp_path):
    """R = limit -> stop = 1.00 (the trigger gave |99.95 - 101.00| / 1.5 = 0.70). Down to 98.00
    (+2 R), the shipped trail sits 1 R above the best: 99.00, so the bounce to 98.80 keeps it and
    the bar up to 99.10 stops it out at 99.00 (with R 0.70 the stop was 98.70: out at 98.80)."""
    assert exits.sized_risk(-1, 101.00, 1.0) == pytest.approx(1.00)
    assert exits.sized_risk(1, 99.05, 0.95) == pytest.approx(0.95)
    logs, dirs = _short_world(tmp_path, DAY)
    bars5(
        os.path.join(dirs["five_sec_dir"], DAY, "BBB"),
        "10:00:00",
        [100.0, 99.8, 99.0, 98.0, 98.8, (98.8, 99.1, 98.8, 99.1), 99.5],
    )
    (x,) = exits.run([DAY], exits.Ladder(exact=True), logs, **dirs)
    assert x["why"] == "stop" and x["exit_time"] == f"{DAY} 10:00:25"
    assert x["net"] == pytest.approx((100.0 - (99.00 + 0.01)) * 100 - 2.0)


def test_a_short_past_600_s_short_of_break_even_closes_as_a_time_stop(tmp_path):
    """From 11-30 (ST10): a short that never got +0.5 R closes at the touch 600 s in, kept in the
    sample (journal reason 'time'), under the exit as logged and a challenger alike; before
    ST10's first day, or with the time stop off, it rides to the flatten."""
    day = "2026-12-09"
    logs, dirs = _short_world(tmp_path, day)
    flat = [100.0, 100.1] * 70  # 700 s around the entry, never near 99.95
    bars5(os.path.join(dirs["five_sec_dir"], day, "BBB"), "10:00:00", flat, day=day)
    for ladder in (
        exits.Ladder(exact=True),
        exits.Ladder.parse("be=0.05,lock=0.5:0.25,trail=1.5,w=0.5"),
    ):
        (x,) = exits.run([day], ladder, logs, **dirs)
        assert x["why"] == "time" and x["exit_time"] == f"{day} 10:10:00"
        assert x["net"] == pytest.approx(
            -(100.0 + 0.01 - 100.0) * 100 - 2.0
        )  # the 10:10:00 bar: 100.00 + half spread
    (x,) = exits.run([day], exits.Ladder(exact=True), logs, short_time_stop=0, **dirs)
    assert x["why"] == "eod"
    assert (
        exits.time_stop_at({"side": "short", "date": "2026-11-27", "entry_time": "10:00:00"}, None)
        is None
    )


def test_a_short_whose_stop_converted_keeps_riding_past_600_s(tmp_path):
    """IB converted the stop (99.95 reached) though the best stayed short of +0.5 R: the algo's
    trail is placed, so no time stop under the exit as logged."""
    day = "2026-12-09"
    logs, dirs = _short_world(tmp_path, day)
    path = [100.0, 99.9, 99.8] + [99.85, 99.9] * 70
    bars5(os.path.join(dirs["five_sec_dir"], day, "BBB"), "10:00:00", path, day=day)
    (x,) = exits.run([day], exits.Ladder(exact=True), logs, **dirs)
    assert x["why"] != "time"


def test_a_challenger_is_judged_against_the_baseline_ladder_given(world):
    """``baseline`` replaces the pre-ladder exit as what the challenger is judged against: X5 on the
    path where it keeps a mini gain the old exit gives back. X5 vs itself differs by nothing."""
    bars5(
        os.path.join(world["five"], DAY, "AAA"),
        "10:00:00",
        [100.0, 100.2, 100.4, (100.1, 100.1, 100.0, 100.0), 99.6, 99.0],
    )
    x5 = exits.Ladder.parse(exits.X5)
    dirs = {"five_sec_dir": world["five"], "minute_dir": world["minute"]}
    old = exits.compare([DAY], x5, world["logs"], **dirs)
    assert old["diff_mean"] > 0.5  # vs the pre-ladder exit, X5 gains its mini win back
    same = exits.compare([DAY], x5, world["logs"], baseline=x5, **dirs)
    assert same["diff_mean"] == 0.0 and same["shipped"] == same["challenger"]
    assert same["baseline"] == "be=0.05,lock=0.5:0.25,trail=1.5,w=0.5"
    assert "baseline: be=0.05" in exits.format_report([DAY], x5, same)
    assert "WARNING" not in exits.format_report([DAY], x5, same)  # no cut, nothing to cost


def test_a_cut_costed_as_a_resting_stop_is_flagged_in_the_report(world):
    """Review 12-19 (#487): a cut judged without cut_lag / cut_bp fills like a resting stop, which
    flatters a software cut; the report names both fields and warns, for challenger and baseline."""
    bars5(os.path.join(world["five"], DAY, "AAA"), "10:00:00", [100.0, 99.6, 99.2, 99.0])
    dirs = {"five_sec_dir": world["five"], "minute_dir": world["minute"]}
    x5 = exits.Ladder.parse(exits.X5)
    resting = exits.Ladder.parse(exits.X5 + ",cut=0.7")
    text = exits.format_report(
        [DAY], resting, exits.compare([DAY], resting, world["logs"], baseline=x5, **dirs)
    )
    assert "cut=0.7,cut_lag=0,cut_bp=0" in text and "WARNING: the challenger's cut" in text
    costed = exits.Ladder.parse(exits.X5 + ",cut=0.7,cut_lag=5")
    text = exits.format_report(
        [DAY], costed, exits.compare([DAY], costed, world["logs"], baseline=resting, **dirs)
    )
    assert "cut=0.7,cut_lag=5,cut_bp=0" in text
    assert "WARNING: the baseline's cut" in text and "WARNING: the challenger's" not in text


def test_the_sample_keeps_break_even_stop_exits(world):
    """The ladder's break-even stop is an exit the replay models: a trade can't leave the sample by
    how it ended (12-16: 11 of 54 trades, all small winners)."""
    rows = [
        [dict(world["trade"], reason=reason)[k] for k in JOURNAL_FIELDS]
        for reason in ("stop", "breakeven-stop", "manual")
    ]
    write_csv(os.path.join(world["logs"], "top_trade_rate_journal.csv"), JOURNAL_FIELDS, rows)
    assert [r["reason"] for r in exits.journal([DAY], world["logs"])] == ["stop", "breakeven-stop"]


def test_the_order_as_logged_on_a_ladder_day_is_ibs_break_even_move_then_x5():
    """From LADDER_FROM the exact replay is the X5 ladder: past the trigger IB moves the stop to the
    logged level (priced off the limit), then X5's lock and its trail 0.5 R behind the best; the day
    before, the same order is the pre-ladder model (a trail a full stop width behind)."""
    day = exits.LADDER_FROM
    trade = dict.fromkeys(JOURNAL_FIELDS, "")
    trade.update(
        date=day, symbol="AAA", side="long", entry_time="10:00:00", shares="100",
        entry_price="100.00", stop_pct="1.0", risk_usd="100", commission="2.0", r_multiple="0.1",
    )  # fmt: skip
    order = {"stop": 99.05, "start": 100.10, "trigger": 100.15}
    prices = [100.0, 100.2, 100.8, 101.6, 101.0, 100.5, 100.0]
    path = [exits.Bar(f"{day} 10:00:{i * 5:02d}", p, p, p, p, 0.0) for i, p in enumerate(prices)]
    x = exits.replay(trade, exits.Ladder(exact=True), path, order)
    # +1.6 R: X5 trails 0.5 R behind 101.6, so the 101.0 bar gaps through it: filled at its open
    assert x["why"] == "stop" and abs(x["net"] - (100.0 - 2.0)) < 1e-6
    old = exits.replay(dict(trade, date="2026-12-15"), exits.Ladder(exact=True),
                       [exits.Bar("2026-12-15" + b.ts[10:], *[getattr(b, k) for k in ("open", "high", "low", "close", "half_spread")]) for b in path],
                       order)  # fmt: skip
    assert old["net"] < x["net"]  # the old model trails a full stop width behind: a lower exit


def test_an_early_cut_closes_at_the_touch_only_while_the_stop_is_beyond_it():
    """``cut=0.7``: 0.7 R against the entry closes at the touch (half spread paid), before the stop
    at 1 R; once the stop has moved past the cut level (break-even), the cut never fires."""
    day = "2026-12-10"
    trade = dict.fromkeys(JOURNAL_FIELDS, "")
    trade.update(
        date=day, symbol="AAA", side="long", entry_time="10:00:00", shares="100",
        entry_price="100.00", stop_pct="1.0", risk_usd="100", commission="2.0", r_multiple="-1",
    )  # fmt: skip

    def path(prices, hs=0.01):
        return [exits.Bar(f"{day} 10:00:{i * 5:02d}", p, p, p, p, hs) for i, p in enumerate(prices)]

    down = path([100.0, 99.6, 99.2, 98.9])
    cut = exits.Ladder.parse("be_entry=0.5,trail=1.5,cut=0.7")
    x = exits.replay(trade, cut, down, None)
    assert x["why"] == "cut" and abs(x["net"] - ((99.2 - 0.01 - 100.0) * 100 - 2.0)) < 1e-6
    base = exits.replay(trade, exits.Ladder.parse("be_entry=0.5,trail=1.5"), down, None)
    assert base["why"] == "stop" and base["net"] < x["net"]
    # up 0.6 R arms the break-even stop at the cost line, above the cut: the stop closes it, never the cut
    back = path([100.0, 100.6, 99.2])
    assert exits.replay(trade, cut, back, None)["why"] == "stop"
    # unlabelled fill fields would hide that this is a resting stop's fill (review 12-19)
    assert exits._label(cut).endswith("cut=0.7,cut_lag=0,cut_bp=0")


def test_a_software_cut_pays_its_detect_and_send_lag_and_slippage():
    """A live cut is software: it sees the touch, then sends a marketable order (review 12-18), so
    it fills later than a resting stop would. ``cut_lag=5``: at the open of the bar 5 s after the
    touching bar; ``cut_lag=10``: the broker stop (1 R) is reached first and fills; ``cut_bp=10``:
    10 bp worse than the touch. Without them the cut is the resting-stop model, unchanged."""
    day = "2026-12-10"
    trade = dict.fromkeys(JOURNAL_FIELDS, "")
    trade.update(
        date=day, symbol="AAA", side="long", entry_time="10:00:00", shares="100",
        entry_price="100.00", stop_pct="1.0", risk_usd="100", commission="2.0", r_multiple="-1",
    )  # fmt: skip
    prices = [100.0, 99.6, 99.2, 99.1, 98.9]  # touches the 0.7 R cut (99.3) at 10:00:10
    path = [exits.Bar(f"{day} 10:00:{i * 5:02d}", p, p, p, p, 0.01) for i, p in enumerate(prices)]

    def run(extra):
        return exits.replay(
            trade, exits.Ladder.parse("be_entry=0.5,trail=1.5,cut=0.7" + extra), path, None
        )

    assert (
        run("")["why"] == "cut" and abs(run("")["net"] - ((99.2 - 0.01 - 100) * 100 - 2.0)) < 1e-6
    )
    lag5 = run(",cut_lag=5")
    assert lag5["why"] == "cut" and lag5["exit_time"].endswith("10:00:15")
    assert abs(lag5["net"] - ((99.1 - 0.01 - 100) * 100 - 2.0)) < 1e-6
    lag10 = run(",cut_lag=10")  # 10:00:20 opens at 98.9, through the 99.0 stop: the stop fills
    assert lag10["why"] == "stop" and abs(lag10["net"] - ((98.9 - 0.01 - 100) * 100 - 2.0)) < 1e-6
    slip = run(",cut_bp=10")
    assert abs(slip["net"] - ((99.2 * (1 - 0.001) - 0.01 - 100) * 100 - 2.0)) < 1e-6
    assert exits._label(exits.Ladder.parse("trail=1.5,cut=0.7,cut_lag=5,cut_bp=10")).endswith(
        "cut=0.7,cut_lag=5,cut_bp=10"
    )
