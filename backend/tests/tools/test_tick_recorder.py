"""Tick-by-tick streams (buffer, budget, cleanup) and the tick recorder."""

import asyncio
import csv
import gzip
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from backtest.recordings import ticks
from ib_async import Contract, TickByTickAllLast, TickByTickBidAsk, Ticker
from ib_async.objects import TickAttribBidAsk, TickAttribLast

from app.core.errors import MarketDataError
from app.core.ib import tick_stream
from app.core.market_calendar import NY

T0 = datetime(2026, 11, 10, 10, 0, 0, tzinfo=NY)


def _bidask(sec, bid=10.0, ask=10.01):
    return TickByTickBidAsk(T0.replace(second=sec), bid, ask, 300, 200, TickAttribBidAsk())


def _last(sec, price=10.005):
    return TickByTickAllLast(
        1, T0.replace(second=sec), price, 100, TickAttribLast(unreported=True), "NSDQ", "T"
    )


class FakeIB:
    def __init__(self):
        self.tickers, self.requests, self.cancelled = {}, [], []

    def isConnected(self):
        return True

    def reqTickByTickData(self, contract, kind, n=0, ignore=False):
        self.requests.append((contract.symbol, kind))
        return self.tickers.setdefault(contract.symbol, Ticker(contract=contract))

    def cancelTickByTickData(self, contract, kind):
        self.cancelled.append((contract.symbol, kind))

    def deliver(self, symbol, *ticks_):
        t = self.tickers[symbol]
        t.tickByTicks = list(ticks_)
        t.updateEvent.emit(t)
        t.tickByTicks = []  # ib_async clears them at the next network read


def _contract(symbol, con_id):
    return Contract(symbol=symbol, conId=con_id)


@pytest.fixture
def streams(monkeypatch):
    ib = FakeIB()
    monkeypatch.setattr(tick_stream.ib_connection, "get_ib", lambda: ib)
    s = tick_stream.TickStreams(max_streams=4)
    s.ib = ib
    return s


def test_read_returns_ticks_after_since_and_starts_both_requests(streams):
    async def go():
        a = _contract("AAA", 1)
        first = streams.read(a)
        assert first["ticks"] == [] and first["seq"] == 0
        assert streams.ib.requests == [("AAA", "BidAsk"), ("AAA", "AllLast")]
        streams.ib.deliver("AAA", _bidask(1), _last(2), _bidask(3, 10.01, 10.02))
        got = streams.read(a, since=0)
        kinds = [r[1] for r in got["ticks"]]
        assert kinds == ["q", "t", "q"] and got["seq"] == 3 and got["dropped"] == 0
        assert got["ticks"][0] == (1, "q", T0.replace(second=1).timestamp(), 10.0, 10.01, 300, 200)
        assert got["ticks"][1][2:] == (
            T0.replace(second=2).timestamp(),
            10.005,
            100,
            "NSDQ",
            "T",
            1,
            0,
        )
        assert [r[0] for r in streams.read(a, since=2)["ticks"]] == [3]
        assert len(streams.ib.requests) == 2  # a second read doesn't re-request

    asyncio.run(go())


def test_overrun_buffer_reports_dropped(streams, monkeypatch):
    monkeypatch.setattr(tick_stream, "BUFFER", 3)

    async def go():
        a = _contract("AAA", 1)
        streams.read(a)
        streams.ib.deliver("AAA", *[_bidask(i) for i in range(1, 6)])
        got = streams.read(a, since=1)  # seq 2..5 wanted; the buffer holds 3..5
        assert [r[0] for r in got["ticks"]] == [3, 4, 5] and got["dropped"] == 1

    asyncio.run(go())


def test_budget_is_two_symbols_and_a_third_is_refused(streams):
    async def go():
        streams.read(_contract("AAA", 1))
        streams.read(_contract("BBB", 2))
        with pytest.raises(MarketDataError, match="budget is full"):
            streams.read(_contract("CCC", 3))
        assert ("CCC", "BidAsk") not in streams.ib.requests  # never asked IB for a 5th request

    asyncio.run(go())


def test_idle_stream_is_cancelled_and_frees_its_budget(streams, monkeypatch):
    monkeypatch.setattr(tick_stream, "LINGER", 0.01)

    async def go():
        streams.read(_contract("AAA", 1))
        await asyncio.sleep(0.05)
        assert streams.active() == 0
        assert streams.ib.cancelled == [("AAA", "BidAsk"), ("AAA", "AllLast")]

    asyncio.run(go())


def test_new_ib_session_forgets_old_streams(streams, monkeypatch):
    async def go():
        streams.read(_contract("AAA", 1))
        monkeypatch.setattr(tick_stream.ib_connection, "get_ib", lambda: FakeIB())
        assert streams.read(_contract("AAA", 1))["seq"] == 0 and streams.active() == 1

    asyncio.run(go())


def test_read_skips_unfinished_files_and_parses_floats(tmp_path):
    d = tmp_path / "2026-11-10"
    d.mkdir()
    (d / "AAA_trades.csv").write_text(
        ",".join(ticks.TRADE_FIELDS) + "\n1.0,10.0,100,NSDQ,T,0,0\n2.0,10.01,50,NYSE,,1,0\n3.0,10"
    )
    rows = ticks.read("2026-11-10", "AAA", "trades", str(tmp_path))
    assert [r["price"] for r in rows] == [10.0, 10.01] and rows[1]["exchange"] == "NYSE"
    assert ticks.read("2026-11-10", "ZZZ", "quotes", str(tmp_path)) == []


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    from tools import tick_recorder as rec

    monkeypatch.setattr(rec, "SYMBOLS", ["AAA"])
    served = []

    def handler(request: httpx.Request) -> httpx.Response:
        served.append(request)
        since = int(request.url.params["since"])
        q = (1, "q", T0.timestamp(), 10.0, 10.01, 300, 200)
        t = (2, "t", T0.timestamp() + 0.5, 10.005, 100, "NSDQ", "T", 0, 0)
        rows = [r for r in (q, t) if r[0] > since]
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {"symbol": "AAA", "seq": 2, "dropped": 0, "ticks": rows},
            },
        )

    algo = rec.TickRecorder()
    algo.dir = str(tmp_path / "ticks")
    algo.backend.http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    algo.served = served
    return algo


def test_recorder_appends_each_tick_once_and_never_trades(recorder):
    async def go():
        await recorder.poll()
        await recorder.poll()  # nothing new: since = 2
        await recorder.close()

    asyncio.run(go())
    with open(f"{recorder.dir}/2026-11-10/AAA_quotes.csv") as f:
        quotes = list(csv.reader(f))
    with open(f"{recorder.dir}/2026-11-10/AAA_trades.csv") as f:
        trades = list(csv.reader(f))
    assert quotes == [ticks.QUOTE_FIELDS, [str(T0.timestamp()), "10.0", "10.01", "300", "200"]]
    assert trades[1][1:] == ["10.005", "100", "NSDQ", "T", "0", "0"] and len(trades) == 2
    assert recorder.quotes == 1 and recorder.trades == 1
    assert [r.method for r in recorder.served] == ["GET", "GET"]
    assert [r.url.params["since"] for r in recorder.served] == ["0", "2"]


def _served_recorder(tmp_path, monkeypatch, answer):
    """A recorder of AAA whose backend answers ``answer(since)`` -> (seq, rows)."""
    from tools import tick_recorder as rec

    monkeypatch.setattr(rec, "SYMBOLS", ["AAA"])
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        since = int(request.url.params["since"])
        asked.append(since)
        seq, rows = answer(since)
        data = {"symbol": "AAA", "seq": seq, "dropped": 0, "ticks": rows}
        return httpx.Response(200, json={"success": True, "data": data})

    algo = rec.TickRecorder()
    algo.dir = str(tmp_path / "ticks")
    algo.backend.http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    return algo, asked


def _quotes_file(tmp_path, rows):
    d = tmp_path / "ticks" / "2026-11-10"
    d.mkdir(parents=True, exist_ok=True)
    lines = [",".join(ticks.QUOTE_FIELDS)] + [",".join(map(str, r)) for r in rows]
    (d / "AAA_quotes.csv").write_text("\n".join(lines) + "\n")
    return d / "AAA_quotes.csv"


def _q(seq, ts, bid):
    return (seq, "q", ts, bid, bid + 0.01, 300, 200)


S = T0.timestamp()


def test_a_restarted_recorder_skips_the_ticks_its_file_already_holds(tmp_path, monkeypatch):
    """12-07 16:05: a restarted recorder read the backend's buffer from seq 0 and appended ~31 s of
    SPY / QQQ ticks again (971 SPY quotes); the day failed tickcheck's order check. Rows stamped
    before the file's last second, and that second's rows already written, are skipped; the rest
    of that second and everything newer is kept."""
    path = _quotes_file(tmp_path, [[S - 1, 10.0, 10.01, 300, 200], [S, 10.1, 10.11, 300, 200]])
    buffer = [
        _q(1, S - 2, 9.9),
        _q(2, S - 1, 10.0),
        _q(3, S, 10.1),
        _q(4, S, 10.2),
        _q(5, S + 1, 10.1),
    ]
    algo, asked = _served_recorder(
        tmp_path, monkeypatch, lambda since: (5, [r for r in buffer if r[0] > since])
    )

    async def go():
        await algo.poll()
        await algo.close()

    asyncio.run(go())
    rows = list(csv.reader(path.read_text().splitlines()))[1:]
    assert [float(r[0]) for r in rows] == [S - 1, S, S, S + 1]
    assert [r[1] for r in rows] == ["10.0", "10.1", "10.2", "10.1"]  # 10.1 again at S+1: new, kept
    assert algo.resent == 3 and algo.quotes == 2 and asked == [0]


def test_after_resuming_the_same_row_again_is_kept(tmp_path, monkeypatch):
    """Only the resume filters: once a row the file lacks is written, a quote equal to one already
    on disk in that same second (a size change back, say) is a real tick."""
    path = _quotes_file(tmp_path, [[S, 10.0, 10.01, 300, 200], [S, 10.1, 10.11, 300, 200]])
    polls = [(2, [_q(1, S, 10.0), _q(2, S, 10.2)]), (3, [_q(3, S, 10.1)])]
    algo, _ = _served_recorder(
        tmp_path, monkeypatch, lambda since: polls[0] if since == 0 else polls[1]
    )

    async def go():
        await algo.poll()  # 10.0 is on disk (skipped), 10.2 is not: resumed
        await algo.poll()  # 10.1 again, after 10.2: new
        await algo.close()

    asyncio.run(go())
    rows = list(csv.reader(path.read_text().splitlines()))[1:]
    assert [r[1] for r in rows] == ["10.0", "10.1", "10.2", "10.1"]
    assert algo.quotes == 2 and algo.resent == 1


def test_a_restarted_backend_is_read_again_from_its_new_stream_start(tmp_path, monkeypatch):
    """A backend restart starts the stream's numbers again: a recorder asking for what came after
    its old seq got nothing and jumped to the new one, losing that read's ticks. It re-reads from 0,
    and the new stream's first ticks (stamped before the file's end) are skipped."""
    path = _quotes_file(tmp_path, [[S, 10.0, 10.01, 300, 200]])
    new_stream = [_q(1, S - 30, 9.0), _q(2, S + 1, 10.2), _q(3, S + 2, 10.3)]
    algo, asked = _served_recorder(
        tmp_path, monkeypatch, lambda since: (3, [r for r in new_stream if r[0] > since])
    )
    algo.seq["AAA"] = 6_000_000  # read before the restart

    async def go():
        await algo.poll()
        await algo.close()

    asyncio.run(go())
    rows = list(csv.reader(path.read_text().splitlines()))[1:]
    assert asked == [6_000_000, 0]
    assert [float(r[0]) for r in rows] == [S, S + 1, S + 2] and algo.seq["AAA"] == 3


def test_tail_reads_back_far_enough_to_hold_the_whole_last_second(tmp_path, monkeypatch):
    from tools import tick_recorder as rec

    monkeypatch.setattr(rec, "TAIL_BYTES", 64)
    rows = [[S - 1, 9.0, 9.01, 1, 1]] + [[S, 10.0 + i / 100, 10.5, 1, 1] for i in range(40)]
    path = _quotes_file(tmp_path, rows)
    last, same = rec._tail(str(path))
    assert last == S and sum(same.values()) == 40
    assert rec._tail(str(tmp_path / "none.csv")) is None


def test_tick_recorder_is_registered_as_a_non_trading_tool():
    from app.services.algos.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "tick_recorder")
    assert entry["trades"] is False and entry["stage"] == "tool"
    assert entry["script"] == "tools/tick_recorder.py"
    assert SimpleNamespace(**entry).records["dir"] == "ticks"


def test_tick_recorder_is_watched_in_every_session_it_records(tmp_path):
    """It records RTH and EXT: a pre-market stall must turn it stale (preflight, Discord),
    not only one in regular hours. IB sends no overnight ticks, so overnight is not watched."""
    import os
    from datetime import datetime

    from app.core.market_calendar import NY
    from app.services.algos import algo_service as svc

    entry = next(a for a in svc.ALGOS if a["key"] == "tick_recorder")
    assert set(entry["records"]["sessions"]) == set(entry["sessions"])
    folder = tmp_path / "ticks" / "2026-11-30"
    folder.mkdir(parents=True)
    path = folder / "SPY_quotes.csv"
    path.write_text("x")
    wrote = datetime(2026, 11, 30, 5, 0, tzinfo=NY).timestamp()
    os.utime(path, (wrote, wrote))
    pre = svc.recording_status(
        entry["records"], datetime(2026, 11, 30, 5, 10, tzinfo=NY), str(tmp_path)
    )
    assert pre["expected"] and pre["stale"]
    night = svc.recording_status(
        entry["records"], datetime(2026, 11, 30, 22, 0, tzinfo=NY), str(tmp_path)
    )
    assert not night["expected"] and not night["stale"]


def test_compress_gzips_finished_days_only_and_read_still_works(tmp_path):
    from datetime import date

    for day in ("2026-11-09", "2026-11-10"):
        d = tmp_path / day
        d.mkdir()
        (d / "AAA_quotes.csv").write_text(
            ",".join(ticks.QUOTE_FIELDS) + "\n1.0,10.0,10.01,300,200\n"
        )
    (tmp_path / "notes").mkdir()  # not a day folder: left alone
    assert ticks.compress(str(tmp_path), before=date(2026, 11, 10), fmt="gzip") == 1
    assert not (tmp_path / "2026-11-09" / "AAA_quotes.csv").exists()
    assert (tmp_path / "2026-11-09" / "AAA_quotes.csv.gz").exists()
    assert (tmp_path / "2026-11-10" / "AAA_quotes.csv").exists()  # today: still being written
    for day in ("2026-11-09", "2026-11-10"):
        assert ticks.read(day, "AAA", "quotes", str(tmp_path))[0]["ask"] == 10.01
    assert ticks.compress(str(tmp_path), before=date(2026, 11, 10), fmt="gzip") == 0  # idempotent
    assert ticks.compress(str(tmp_path / "missing")) == 0


pq = pytest.importorskip("pyarrow")


def _day(tmp_path, quotes, trades, day="2026-11-09"):
    d = tmp_path / day
    d.mkdir(exist_ok=True)
    (d / "AAA_quotes.csv").write_text(",".join(ticks.QUOTE_FIELDS) + "\n" + quotes)
    (d / "AAA_trades.csv").write_text(",".join(ticks.TRADE_FIELDS) + "\n" + trades)
    return d


QUOTES = "1795496404.3,723.29,723.38,300,200\n1795496404.301,723.3,723.38,100,200\n1795496405.123,723.3,723.39,1500,40\n"
TRADES = "1795496404.3,723.335,100,NSDQ,,0,0\n1795496405,723.3199,25.5,ARCA,12 37,1,0\n"


def test_parquet_round_trips_every_value_exactly(tmp_path):
    from datetime import date

    csv_q = None
    d = _day(tmp_path, QUOTES, TRADES)
    csv_q, csv_t = (ticks.read("2026-11-09", "AAA", k, str(tmp_path)) for k in ("quotes", "trades"))
    assert ticks.compress(str(tmp_path), before=date(2026, 11, 10)) == 2
    assert (d / "AAA_quotes.parquet").exists() and not (d / "AAA_quotes.csv").exists()
    assert not list(d.glob("*.tmp"))
    assert (
        ticks.read("2026-11-09", "AAA", "quotes", str(tmp_path)) == csv_q
    )  # same dicts, same floats
    got_t = ticks.read("2026-11-09", "AAA", "trades", str(tmp_path))
    assert got_t == csv_t and got_t[1]["size"] == 25.5 and got_t[1]["conditions"] == "12 37"
    assert ticks.compress(str(tmp_path), before=date(2026, 11, 10)) == 0  # idempotent


def test_a_value_that_does_not_round_trip_stays_csv_and_is_gzipped(tmp_path):
    from datetime import date

    # a price with 5 decimals can't be held as 1/10,000 units exactly
    d = _day(tmp_path, QUOTES + "1795496406.0,723.123456,723.4,1,1\n", TRADES)
    before = ticks.read("2026-11-09", "AAA", "quotes", str(tmp_path))
    ticks.compress(str(tmp_path), before=date(2026, 11, 10))
    assert (d / "AAA_quotes.csv.gz").exists() and not (d / "AAA_quotes.parquet").exists()
    assert (d / "AAA_trades.parquet").exists()  # the other file still converts
    assert ticks.read("2026-11-09", "AAA", "quotes", str(tmp_path)) == before


def test_non_finite_values_fall_back_to_gzip(tmp_path):
    from datetime import date

    d = _day(tmp_path, QUOTES + "1795496406.0,nan,723.4,1,1\n", TRADES)
    ticks.compress(str(tmp_path), before=date(2026, 11, 10))
    assert (d / "AAA_quotes.csv.gz").exists() and not (d / "AAA_quotes.parquet").exists()


def test_a_torn_last_line_is_dropped_like_read_does(tmp_path):
    from datetime import date

    d = _day(tmp_path, QUOTES + "1795496406.0,723.5", TRADES)
    n = len(ticks.read("2026-11-09", "AAA", "quotes", str(tmp_path)))
    ticks.compress(str(tmp_path), before=date(2026, 11, 10))
    assert (d / "AAA_quotes.parquet").exists()
    assert len(ticks.read("2026-11-09", "AAA", "quotes", str(tmp_path))) == n == 3


def test_without_pyarrow_the_days_are_gzipped(tmp_path, monkeypatch):
    from datetime import date

    d = _day(tmp_path, QUOTES, TRADES)
    monkeypatch.setattr(ticks, "_have_pyarrow", lambda: False)
    assert ticks.compress(str(tmp_path), before=date(2026, 11, 10)) == 2
    assert (d / "AAA_quotes.csv.gz").exists() and not (d / "AAA_quotes.parquet").exists()


def test_chunked_conversion_matches_a_single_pass_and_sizes_stay_one_type(tmp_path, monkeypatch):
    from datetime import date

    rows = "".join(
        f"{1795496404 + i}.{i % 1000:03d},10.{i % 90:02d},10.{i % 90 + 1:02d},{100 * (i % 7 + 1)},200\n"
        for i in range(400)
    )
    trades = "".join(
        f"{1795496404 + i},10.{i % 90:02d},{1 if i < 399 else 2.5},NSDQ,,0,0\n" for i in range(400)
    )
    d = _day(tmp_path, rows, trades)
    want_q = ticks.read("2026-11-09", "AAA", "quotes", str(tmp_path))
    want_t = ticks.read("2026-11-09", "AAA", "trades", str(tmp_path))
    monkeypatch.setattr(ticks, "BLOCK", 2000)  # many chunks per file
    assert ticks.compress(str(tmp_path), before=date(2026, 11, 10)) == 2
    import pyarrow.parquet as pq

    assert pq.ParquetFile(d / "AAA_quotes.parquet").num_row_groups > 3
    assert ticks.read("2026-11-09", "AAA", "quotes", str(tmp_path)) == want_q
    got = ticks.read("2026-11-09", "AAA", "trades", str(tmp_path))
    assert (
        got == want_t and got[-1]["size"] == 2.5
    )  # a fractional size in the LAST chunk: whole file is float


def test_a_day_is_closed_when_its_date_is_over_and_the_files_are_idle(tmp_path):
    import os
    import time
    from datetime import date

    d = _day(tmp_path, QUOTES, TRADES, day="2020-01-02")
    assert not ticks.is_closed(str(d), date(2020, 1, 2), date(2020, 1, 2))  # today: still open
    assert not ticks.is_closed(
        str(d), date(2020, 1, 2), date(2020, 1, 3)
    )  # just written: a late tick may come
    old = time.time() - 3600
    for f in d.iterdir():
        os.utime(f, (old, old))
    assert ticks.is_closed(str(d), date(2020, 1, 2), date(2020, 1, 3))
    assert ticks.compress(str(tmp_path)) == 2  # the default path: closed days only
    assert (d / "AAA_quotes.parquet").exists()


def test_a_recently_written_past_day_waits_for_the_next_run(tmp_path):
    d = _day(tmp_path, QUOTES, TRADES, day="2020-01-02")  # a date long gone, files written just now
    assert ticks.compress(str(tmp_path)) == 0
    assert (d / "AAA_quotes.csv").exists()


def test_a_chunk_over_pyarrows_default_row_group_size_still_converts(tmp_path):
    """Found by a full simulated day: pyarrow splits a write of more than 1,048,576 rows into
    several row groups, which broke the one-group-per-chunk verification and silently sent every
    real day (SPY has more quote rows than that) to gzip."""
    from datetime import date

    import pyarrow.parquet as pq

    n = 1_100_000
    d = tmp_path / "2026-11-09"
    d.mkdir()
    with open(d / "AAA_quotes.csv", "w") as f:
        f.write(",".join(ticks.QUOTE_FIELDS) + "\n")
        f.writelines(
            f"{1795496404 + i * 0.001:.3f},10.0{i % 9},10.1{i % 7},100,200\n" for i in range(n)
        )
    (d / "AAA_trades.csv").write_text(",".join(ticks.TRADE_FIELDS) + "\n" + TRADES)
    assert ticks.compress(str(tmp_path), before=date(2026, 11, 10)) == 2
    assert (d / "AAA_quotes.parquet").exists() and not (d / "AAA_quotes.csv.gz").exists()
    assert pq.ParquetFile(d / "AAA_quotes.parquet").metadata.num_rows == n
    rows = ticks.read("2026-11-09", "AAA", "quotes", str(tmp_path))
    assert len(rows) == n and rows[-1]["ts"] == round(1795496404 + (n - 1) * 0.001, 3)


def test_compress_measures_gzip_before_converting_and_reports_the_rule(tmp_path):
    from datetime import date

    _day(tmp_path, QUOTES * 400, TRADES * 400)
    src = tmp_path / "2026-11-09" / "AAA_quotes.csv"
    expected = len(gzip.compress(src.read_bytes(), compresslevel=6))
    assert abs(ticks.gzip_size(str(src)) - expected) <= 16  # same bytes, header fields may differ
    sizes: list[dict] = []
    assert ticks.compress(str(tmp_path), before=date(2026, 11, 10), sizes=sizes) == 2
    by = {r["file"]: r for r in sizes}
    q = by["2026-11-09/AAA_quotes.csv"]
    assert q["kept"] == "parquet" and q["csv"] > q["gzip"] > 0 and q["kept_bytes"] > 0
    text = ticks.size_report(sizes)
    assert "gzip -6" in text and "rule: >= 25%" in text
    assert ("keep Parquet" in text) != ("PROPOSE gzip" in text)
    fake = [{"file": "f", "csv": 100, "gzip": 100, "kept": "parquet", "kept_bytes": 80}]
    assert "PROPOSE gzip" in ticks.size_report(fake)  # 20% smaller is not enough
    fake[0]["kept_bytes"] = 75
    assert "keep Parquet" in ticks.size_report(fake)
    assert ticks.size_report([]) == "size: no files converted"
