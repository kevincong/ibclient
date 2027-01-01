"""The quote recorder, its files and the simulated-vs-recorded spread report."""

import asyncio
import csv
from datetime import date, datetime

import httpx
import pytest
from backtest.bars import DataStore
from backtest.recordings import quotes
from backtest.sources import fetch

from app.core.market_calendar import NY

DAY = date(2026, 11, 10)  # a Tuesday


def test_windows_cover_the_clock_and_wrap_midnight():
    assert quotes.window("03:59") == quotes.window("20:00") == quotes.window("00:00") == "overnight"
    assert quotes.window("04:00") == "pre 04-07"
    assert quotes.window("09:29") == "pre 07-09:30"
    assert quotes.window("09:30") == quotes.window("15:59") == "regular"
    assert quotes.window("16:00") == quotes.window("19:59") == "after 16-20"


def test_labels_follow_the_market_calendar_not_only_the_clock():
    def at(y, m, d, hh, mm):
        return quotes.label_at(datetime(y, m, d, hh, mm, tzinfo=NY).timestamp())

    assert at(2026, 11, 10, 12, 0) == "regular" and at(2026, 11, 10, 21, 0) == "overnight"
    # IB's 24/7 weekend session: Friday night and Saturday noon trade nowhere else
    assert at(2026, 12, 18, 21, 0) == at(2026, 12, 19, 12, 0) == "closed"
    assert at(2026, 12, 20, 19, 59) == "closed" and at(2026, 12, 20, 20, 0) == "overnight"
    assert at(2026, 11, 26, 12, 0) == "closed"  # Thanksgiving
    # the day after Thanksgiving closes at 13:00: its afternoon is after hours
    assert at(2026, 11, 27, 12, 59) == "regular" and at(2026, 11, 27, 14, 0) == "after 16-20"


def test_closed_market_quotes_stay_out_of_the_weekday_windows(tmp_path):
    store = DataStore(str(tmp_path / "data"))
    fetch.generate(store, ["AAA"], 1, DAY, seed=3, say=lambda _: None)
    tue = datetime(2026, 11, 10, 12, 0, tzinfo=NY).timestamp()
    sat = datetime(2026, 12, 19, 12, 0, tzinfo=NY).timestamp()
    _write(tmp_path / "quotes", DAY, "AAA", [(tue + 5 * i, 50.0, 50.05, True) for i in range(40)])
    _write(
        tmp_path / "quotes",
        date(2026, 12, 19),
        "AAA",
        [(sat + 5 * i, 50.0, 50.5, True) for i in range(60)],
    )

    aaa = quotes.compare(str(tmp_path / "quotes"), store.root, sim_days=[DAY])["rows"][0]
    regular, closed = aaa["windows"]["regular"], aaa["windows"]["closed"]
    assert regular["real"]["n"] == 40 and regular["real"]["median"] == pytest.approx(10.0, abs=0.1)
    assert closed["real"]["n"] == 60 and closed["sim"] is None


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
    from tools import quote_recorder as rec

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
    from app.services.algos.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "quote_recorder")
    assert entry["trades"] is False and entry["stage"] == "tool"
    assert entry["script"] == "tools/quote_recorder.py"


def test_follow_mode_records_what_the_followed_ledgers_hold_each_second(
    recorder, broker, tmp_path, monkeypatch
):
    """Held positions' quotes with the touch's sizes go to their own folder: the followed algo's
    ledger (read only) says what it holds; a symbol it no longer holds stops being followed."""
    from tools import quote_recorder as rec

    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "top_trade_rate.owned.json").write_text('{"AAA": {"shares": 40}, "OLD": {"shares": 0}}')
    monkeypatch.setattr(rec, "FOLLOW", ["top_trade_rate"])
    recorder.ledger_dir = str(logs)
    recorder.held_dir = str(tmp_path / "held")
    broker.quotes["AAA"] = {**broker.quotes["AAA"], "bid_size": 300.0, "ask_size": 1200.0}

    async def go():
        await recorder.poll_held()
        (logs / "top_trade_rate.owned.json").write_text("{}")  # flat again
        await recorder.poll_held()  # within LEDGER_SECONDS: the cached list
        recorder._ledgers_at -= rec.LEDGER_SECONDS
        await recorder.poll_held()  # re-read: nothing held, nothing polled
        await recorder.close()

    asyncio.run(go())
    with open(f"{recorder.held_dir}/{DAY}/AAA.csv") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2 and (rows[0]["bid_size"], rows[0]["ask_size"]) == ("300.0", "1200.0")
    assert recorder.held_rows == 2 and recorder.held == []
    assert not (tmp_path / "held" / str(DAY) / "OLD.csv").exists()
    assert (logs / "top_trade_rate.owned.json").read_text() == "{}"  # never written
    assert broker.orders == [] and not any(r.method == "POST" for r in broker.requests)


def test_a_file_started_without_sizes_keeps_its_columns(recorder, broker):
    """The day the sizes arrive, a file already written with the older header stays aligned."""
    old = ["ts", "ny", "session", "bid", "ask", "last", "spread_pct", "data_type", "live"]
    folder = f"{recorder.dir}/{DAY}"
    import os

    os.makedirs(folder)
    with open(f"{folder}/AAA.csv", "w", newline="") as f:
        csv.writer(f).writerow(old)
    broker.quotes["AAA"] = {**broker.quotes["AAA"], "bid_size": 300.0, "ask_size": 1200.0}

    async def go():
        await recorder.poll()
        await recorder.close()

    asyncio.run(go())
    with open(f"{folder}/AAA.csv", newline="") as f:
        lines = list(csv.reader(f))
    assert lines[0] == old and len(lines) == 2 and len(lines[1]) == len(old)  # one header, aligned
    assert [(q.bid, q.ask) for q in quotes.read(DAY, "AAA", recorder.dir)] == [(9.99, 10.01)]
    with open(f"{folder}/BBB.csv", newline="") as f:  # a new file gets the sizes
        assert next(csv.reader(f))[-2:] == ["bid_size", "ask_size"]


def test_follow_mode_caps_the_symbols_newest_fills_first(recorder, tmp_path, monkeypatch):
    """Each followed symbol holds a quote line: past QREC_FOLLOW_MAX the newest fills win."""
    from tools import quote_recorder as rec

    logs = tmp_path / "logs"
    logs.mkdir()
    entries = {
        s: {"shares": 10, "updated": t} for s, t in (("OLD", 1.0), ("MID", 2.0), ("NEW", 3.0))
    }
    (logs / "top_trade_rate.owned.json").write_text(__import__("json").dumps(entries))
    monkeypatch.setattr(rec, "FOLLOW", ["top_trade_rate"])
    monkeypatch.setattr(rec, "FOLLOW_MAX", 2)
    recorder.ledger_dir = str(logs)
    assert recorder.held_symbols() == ["MID", "NEW"]
    asyncio.run(recorder.close())
