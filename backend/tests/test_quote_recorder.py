"""The quote recorder, its files and the simulated-vs-recorded spread report."""

import asyncio
import csv
from datetime import date, datetime

import httpx
import pytest
from backtest import fetch, quotes
from backtest.data import DataStore

from app.core.market_calendar import NY

DAY = date(2026, 11, 10)  # a Tuesday


def test_windows_cover_the_clock_and_wrap_midnight():
    assert quotes.window("03:59") == quotes.window("20:00") == quotes.window("00:00") == "overnight"
    assert quotes.window("04:00") == "pre 04-07"
    assert quotes.window("09:29") == "pre 07-09:30"
    assert quotes.window("09:30") == quotes.window("15:59") == "regular"
    assert quotes.window("16:00") == quotes.window("19:59") == "after 16-20"


def _write(root, day, symbol, rows):
    folder = root / str(day)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{symbol}.csv", "w", newline="") as f:
        w = csv.DictWriter(f, quotes.FIELDS)
        w.writeheader()
        for ts, bid, ask, live in rows:
            ny = datetime.fromtimestamp(ts, NY).isoformat(timespec="seconds")
            w.writerow({"ts": ts, "ny": ny, "bid": bid, "ask": ask, "live": live})


def test_read_keeps_live_two_sided_quotes_only(tmp_path):
    t = datetime(2026, 11, 10, 10, 0, tzinfo=NY).timestamp()
    rows = [
        (t + 10, 10.0, 10.02, True),
        (t, 10.0, 10.01, True),
        (t + 5, 10.0, 10.01, False),  # delayed / no prices
        (t + 15, 10.02, 10.0, True),  # crossed
        (t + 20, "", "", True),  # backend error row
    ]
    _write(tmp_path, DAY, "ABC", rows)
    with open(tmp_path / str(DAY) / "ABC.csv", "a") as f:
        f.write("1.0,2026")  # torn last line
    got = quotes.read(DAY, "ABC", str(tmp_path))
    assert [q.ts for q in got] == [t, t + 10]
    assert got[1].spread_bps == pytest.approx(0.02 / 10.01 * 1e4)
    assert quotes.recorded(str(tmp_path)) == [(DAY, "ABC")]


def test_compare_puts_recorded_and_simulated_spreads_side_by_side(tmp_path):
    store = DataStore(str(tmp_path / "data"))
    fetch.generate(store, ["AAA"], 1, DAY, seed=3, say=lambda _: None)
    open_ = datetime(2026, 11, 10, 9, 30, tzinfo=NY).timestamp()
    night = datetime(2026, 11, 10, 2, 0, tzinfo=NY).timestamp()
    rows = [(open_ + 5 * i, 50.0, 50.05, True) for i in range(40)]  # 10 bp
    rows += [(night + 5 * i, 50.0, 50.25, True) for i in range(40)]  # ~50 bp, no bars
    rows += [(open_ - 3600 + 5 * i, 50.0, 50.1, True) for i in range(10)]  # too few to count
    _write(tmp_path / "quotes", DAY, "AAA", sorted(rows))
    _write(tmp_path / "quotes", DAY, "ZZZ", rows[:40])  # no bars for it

    result = quotes.compare(str(tmp_path / "quotes"), store.root, sim_days=[DAY])
    aaa, zzz = result["rows"]
    regular = aaa["windows"]["regular"]
    assert regular["real"]["median"] == pytest.approx(10.0, abs=0.1) and regular["real"]["n"] == 40
    assert regular["sim"]["n"] > 1000 and regular["ratio"] == pytest.approx(
        regular["real"]["median"] / regular["sim"]["median"]
    )
    overnight = aaa["windows"]["overnight"]
    assert overnight["sim"] is None and overnight["ratio"] is None  # IB has no overnight bars
    assert overnight["real"]["median"] == pytest.approx(49.9, abs=0.1)
    assert aaa["sim_days"] == [DAY, DAY, 1]
    assert zzz["sim_days"] is None and zzz["windows"]["regular"]["sim"] is None
    text = quotes.format_report(result)
    assert "AAA: recorded" in text and "no bars to simulate" in text and "x" in text
    # Too few quotes in a window (and no bars there): no cell rather than a noisy median.
    assert "pre 07-09:30" not in aaa["windows"]


@pytest.fixture
def recorder(broker, tmp_path, monkeypatch):
    from utils import quote_recorder as rec

    monkeypatch.setattr(rec, "SYMBOLS", ["AAA", "BBB"])
    now = datetime(2026, 11, 10, 18, 30, tzinfo=NY)
    monkeypatch.setattr(rec, "now_ny", lambda: now)
    broker.quotes["AAA"] = {
        "bid": 9.99,
        "ask": 10.01,
        "last": 10.0,
        "spread_pct": 0.2,
        "data_type": "live",
        "live": True,
    }  # no quote for BBB: the backend answers 500
    algo = rec.QuoteRecorder()
    algo.dir = str(tmp_path / "quotes")
    algo.backend.http = httpx.AsyncClient(
        transport=httpx.MockTransport(broker.handler), base_url="http://test"
    )
    return algo


def test_recorder_writes_a_row_per_symbol_and_never_trades(recorder, broker):
    async def go():
        await recorder.poll()
        await recorder.poll()
        await recorder.close()

    asyncio.run(go())
    with open(f"{recorder.dir}/{DAY}/AAA.csv") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2 and rows[0]["session"] == "EXT" and rows[0]["bid"] == "9.99"
    assert rows[0]["ny"] == "2026-11-10T18:30:00-05:00"
    with open(f"{recorder.dir}/{DAY}/BBB.csv") as f:
        failed = list(csv.DictReader(f))
    assert [r["data_type"] for r in failed] == ["error", "error"]  # a gap, not a quiet market
    assert recorder.rows == 4 and recorder.failed == 2
    assert [(q.bid, q.ask) for q in quotes.read(DAY, "AAA", recorder.dir)] == [(9.99, 10.01)] * 2
    assert broker.orders == [] and not any(r.method == "POST" for r in broker.requests)


def test_quote_recorder_is_registered_as_a_non_trading_tool():
    from app.services.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "quote_recorder")
    assert entry["trades"] is False and entry["stage"] == "tool"
    assert entry["script"] == "utils/quote_recorder.py"


def test_rows_inside_a_known_outage_are_not_market_data(tmp_path):
    day = datetime(2026, 11, 24, 13, 0, tzinfo=NY)
    t = day.timestamp()
    rows = [(t, 10.0, 10.01, True), (t + 600, 10.0, 10.01, True), (t + 7200, 10.0, 10.02, True)]
    _write(tmp_path, day.date(), "ABC", rows)
    assert len(quotes.read(day.date(), "ABC", str(tmp_path))) == 3
    (tmp_path / "outages.json").write_text(
        '[["2026-11-24T13:05:20-05:00", "2026-11-24T14:00:00-05:00"]]'
    )
    assert [q.ts for q in quotes.read(day.date(), "ABC", str(tmp_path))] == [t, t + 7200]
    assert quotes.recorded(str(tmp_path)) == [(day.date(), "ABC")]
