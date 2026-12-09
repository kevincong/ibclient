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


def bars5(path, start_hms, prices, spread=0.02):
    """5-s TRADES bars at `prices` (o=h=l=c) and BID_ASK bars around them."""
    h, m, s = map(int, start_hms.split(":"))
    t0 = h * 3600 + m * 60 + s
    trades, quotes = [], []
    for i, p in enumerate(prices):
        t = t0 + 5 * i
        ts = f"{DAY} {t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}-05:00"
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
