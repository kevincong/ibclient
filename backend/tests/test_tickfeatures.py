"""backtest.tickfeatures: per-second features see only the past; labels are the future; the trade
classification matches app.core.order_flow."""

import csv
from datetime import datetime

from backtest import tickfeatures as TF
from backtest.ticks import QUOTE_FIELDS, TRADE_FIELDS

from app.core.market_calendar import NY
from app.core.order_flow import Quote, Trade, classify_trades

DAY = "2026-11-09"  # a Monday, a full trading day
OPEN = datetime.fromisoformat(f"{DAY}T09:30:00").replace(tzinfo=NY).timestamp()


def _write(root, quotes, trades, sym="SPY"):
    d = root / DAY
    d.mkdir(parents=True, exist_ok=True)
    for kind, fields, rows in (("quotes", QUOTE_FIELDS, quotes), ("trades", TRADE_FIELDS, trades)):
        with open(d / f"{sym}_{kind}.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(fields)
            w.writerows(rows)


def test_classification_matches_order_flow():
    # binary-exact prices: a print exactly at the mid must reach the tick test in both implementations
    qs = [
        {"ts": OPEN + 0.0, "bid": 100.0, "ask": 101.0},
        {"ts": OPEN + 1.0, "bid": 100.0, "ask": 101.0},
        {"ts": OPEN + 5.0, "bid": 100.0, "ask": 102.0},
    ]
    ts = [
        {"ts": OPEN + 0.5, "price": 101.0, "size": 10},  # at the ask
        {"ts": OPEN + 0.6, "price": 100.0, "size": 10},  # at the bid
        {"ts": OPEN + 1.5, "price": 100.5, "size": 10},  # at the mid: tick test (up)
        {"ts": OPEN + 4.0, "price": 100.5, "size": 10},  # quote 3 s old: tick test (zero tick)
        {"ts": OPEN + 6.0, "price": 101.5, "size": 10},  # above the mid
    ]
    mine = TF.classify(ts, qs)
    dt = lambda x: datetime.fromtimestamp(x, NY)  # noqa: E731
    ref = classify_trades(
        [Trade(dt(t["ts"]), t["price"], t["size"]) for t in ts],
        [Quote(dt(q["ts"]), q["bid"], q["ask"]) for q in qs],
    )
    assert mine == [side for _, side, _ in ref] == [1, -1, 1, 1, 1]


def test_rows_use_only_the_past_and_labels_the_future(tmp_path):
    quotes = [
        [OPEN + 0.2, 100.00, 100.02, 400, 100],
        [OPEN + 1.5, 100.00, 100.02, 100, 300],  # in second 2
        [OPEN + 1.9, 100.02, 100.02, 100, 100],  # locked: ignored
        [OPEN + 10.5, 100.10, 100.12, 200, 200],  # in second 11
    ]
    trades = [
        [OPEN + 0.5, 100.02, 50, "ARCA", "", 0, 0],  # buy, second 1
        [OPEN + 0.7, 100.00, 20, "ARCA", "", 0, 0],  # sell, second 1
        [OPEN + 0.8, 100.01, 3, "FINRA", "", 1, 0],  # unreported odd lot
    ]
    _write(tmp_path, quotes, trades)
    rows = TF.features(DAY, "SPY", str(tmp_path))
    assert len(rows) == 6.5 * 3600
    r1, r2 = rows[0], rows[1]
    assert r1["ny"] == "09:30:01" and abs(r1["mid"] - 100.01) < 1e-9
    assert (
        r1["l1_imb"] == (400 - 100) / 500 and r1["micro_bp"] > 0
    )  # bid heavy: microprice above the mid
    assert (r1["buy_vol"], r1["sell_vol"], r1["unreported_vol"], r1["prints"]) == (50, 20, 3, 3)
    assert r1["flow_imb_5"] == (50 - 20) / 70
    assert (
        r2["l1_imb"] == (100 - 300) / 400 and r2["quote_updates"] == 2
    )  # the locked row isn't the state
    assert (
        abs(rows[9]["mid"] - 100.01) < 1e-9 and abs(rows[10]["mid"] - 100.11) < 1e-9
    )  # 09:30:10 still the old quote
    assert abs(r1["fwd_30"] - (100.11 / 100.01 - 1) * 1e4) < 1e-9  # the future only as a label
    assert rows[9]["fwd_1"] > 0 and abs(rows[9]["ret_5"]) < 1e-9
    assert rows[-1]["fwd_1"] is None and rows[0]["ret_5"] is None


def test_the_command_writes_a_file_per_symbol(tmp_path):
    _write(tmp_path / "ticks", [[OPEN + 0.2, 100.0, 100.02, 100, 100]], [])
    text = TF.run(DAY, ["SPY"], str(tmp_path / "out"), str(tmp_path / "ticks"))
    out = tmp_path / "out" / f"{DAY}_SPY.csv"
    assert out.exists() and "23400 seconds" in text
    with open(out) as f:
        head = next(csv.reader(f))
    assert head == TF.FIELDS and all(not h.startswith("fwd_") for h in TF.FEATURES)
