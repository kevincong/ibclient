"""backtest.columnar's reading / writing helpers and the readers that use them: a data file reads the same
from its Parquet as from its CSV, a writer leaves Parquet, and only finished files are converted."""

import csv
import os
from datetime import date

import pytest
from backtest import book, columnar
from backtest.bars import DataStore
from backtest.performance import exits
from backtest.recordings import quotes, scans, sysmem


def _write(path, header, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return str(path)


def test_dict_rows_same_from_parquet_as_from_csv(tmp_path):
    p = _write(
        str(tmp_path / "a.csv"),
        ["ts", "slot", "x", "e"],
        [["1.5", "0930", "3", ""], ["2", "1000", "-1", "z"]],
    )
    from_csv = list(columnar.dict_rows(p, recording=True))
    columnar.convert_in_place(p)
    assert not os.path.exists(p) and os.path.exists(str(tmp_path / "a.parquet"))
    from_pq = list(columnar.dict_rows(p))
    assert [r["slot"] for r in from_pq] == ["0930", "1000"]  # leading zeros stay text
    assert [r["e"] for r in from_pq] == ["", "z"]  # null reads back as ""
    assert [{k: (float(v) if k in ("ts", "x") else v) for k, v in r.items()} for r in from_pq] == [
        {k: (float(v) if k in ("ts", "x") else v) for k, v in r.items()} for r in from_csv
    ]


def test_names_parquet_only_except_recordings_and_never_temp_files(tmp_path):
    for n in ("B.parquet", "C.parquet", "D.tmp.parquet", "E.writing.csv", "x.json"):
        (tmp_path / n).write_text("")
    assert columnar.names(str(tmp_path)) == ["B.csv", "C.csv"]
    (tmp_path / "A.csv").write_text("")  # a recording's open day, or a CSV nobody converted
    (tmp_path / "C.csv").write_text("")
    assert columnar.names(str(tmp_path), recording=True) == ["A.csv", "B.csv", "C.csv"]
    with pytest.raises(columnar.UnconvertedCSV, match="convert_in_place"):
        columnar.names(str(tmp_path))  # a bar folder with a CSV in it: refused, not silently short
    assert columnar.names(str(tmp_path / "missing")) == []


def test_stored_parquet_only_except_recordings(tmp_path):
    p = str(tmp_path / "a.csv")
    assert columnar.stored(p) is None and columnar.stored(p, recording=True) is None
    (tmp_path / "a.csv").write_text("x\n1\n")
    assert columnar.stored(p, recording=True) == p
    with pytest.raises(columnar.UnconvertedCSV):
        columnar.stored(p)
    with pytest.raises(columnar.UnconvertedCSV):
        list(columnar.dict_rows(p))
    (tmp_path / "a.parquet").write_text("")
    assert columnar.stored(p) == columnar.stored(p, recording=True) == str(tmp_path / "a.parquet")


def test_datastore_saves_parquet_and_reads_it_back(tmp_path):
    store = DataStore(str(tmp_path))
    rows = [
        {
            "date": "2026-12-01 09:30:00-05:00",
            "open": 1,
            "high": 2,
            "low": 0.5,
            "close": 1.5,
            "volume": 100,
        }
    ]
    assert store.save("AAA", rows) == 1
    assert os.listdir(tmp_path / "1min") == ["AAA.parquet"]
    assert DataStore(str(tmp_path)).symbols() == ["AAA"]
    again = DataStore(str(tmp_path))
    assert (
        again.save("AAA", [{**rows[0], "date": "2026-12-01 09:31:00-05:00"}]) == 2
    )  # merges what it read
    assert [b.close for b in DataStore(str(tmp_path)).bars("AAA")] == [1.5, 1.5]


def test_recording_readers_read_parquet(tmp_path):
    d = date(2026, 12, 1)
    _write(
        str(tmp_path / "book" / str(d) / "AAA.csv"),
        book.FIELDS,
        [["2", "10", "10.1", "0.2", "", ""], ["1", "10", "10.1", "", "", ""]],
    )
    _write(
        str(tmp_path / "quotes" / str(d) / "AAA.csv"),
        ["ts", "bid", "ask", "live"],
        [["1", "10", "10.1", "True"]],
    )
    _write(
        str(tmp_path / "scans" / str(d) / "HOT.csv"),
        scans.FIELDS,
        [["1", "x", "09:35", "0", "AAA"], ["2", "x", "09:40", "-1", ""]],
    )
    _write(str(tmp_path / "sysmem" / str(d) / "system.csv"), ["ts", "free_pct"], [["1", "50"]])
    _write(
        str(tmp_path / "ttr_5s" / str(d) / "AAA_trades.csv"),
        ["date", "open", "high", "low", "close", "volume"],
        [["2026-12-01 09:30:05-05:00", "1", "2", "0.5", "1.5", "10"]],
    )

    def read_all():
        return (
            book.read(d, "AAA", root=str(tmp_path / "book")),
            book.recorded(str(tmp_path / "book")),
            quotes.read(d, "AAA", root=str(tmp_path / "quotes")),
            quotes.recorded(str(tmp_path / "quotes")),
            scans.read(str(tmp_path / "scans"), d, "HOT"),
            scans.symbols_on(str(tmp_path / "scans"), d),
            scans.recorded_slots(str(tmp_path / "scans"), d, "HOT"),
            sysmem.read(str(d), "system.csv", root=tmp_path / "sysmem"),
        )

    with pytest.raises(columnar.UnconvertedCSV):  # bars: Parquet only
        exits._read_bars(str(tmp_path / "ttr_5s" / str(d) / "AAA_trades.csv"), 19)
    before = read_all()[:8]  # the recordings read from their CSVs
    for root, _, fs in os.walk(tmp_path):
        for f in fs:
            os.utime(os.path.join(root, f), (1, 1))  # finished: idle long enough
    assert before[0] and before[2] and before[4]
    done = columnar.convert_finished(str(tmp_path), "2026-12-02", free=lambda: 80)
    assert done["converted"] == 5 and not any(
        n.endswith(".csv") for _, _, fs in os.walk(tmp_path) for n in fs
    )
    after = read_all()
    assert after[:7] == before[:7]
    assert len(exits._read_bars(str(tmp_path / "ttr_5s" / str(d) / "AAA_trades.csv"), 19)) == 1
    assert [{k: float(v) for k, v in r.items()} for r in after[7]] == [
        {k: float(v) for k, v in r.items()} for r in before[7]
    ]


def test_save_bars_leaves_parquet_and_merges(tmp_path):
    p = str(tmp_path / "d" / "AAA_trades.csv")
    bar = {
        "date": "2026-12-01 09:30:05-05:00",
        "open": 1,
        "high": 2,
        "low": 0.5,
        "close": 1.5,
        "volume": 10,
    }
    exits.save_bars(p, [bar])
    exits.save_bars(p, [{**bar, "date": "2026-12-01 09:30:10-05:00"}])
    assert os.listdir(tmp_path / "d") == ["AAA_trades.parquet"]
    assert len(exits._read_bars(p, 19)) == 2


def test_only_finished_files_convert(tmp_path):
    today = "2026-12-02"
    for rel in (
        "book/2026-12-01/A.csv",
        "book/2026-12-02/A.csv",
        "ticks/2026-12-01/SPY_quotes.csv",
        "1min/A.csv",
    ):
        _write(str(tmp_path / rel), ["x"], [["1"]])
    old = 1_000_000_000
    for d, _, fs in os.walk(tmp_path):
        for f in fs:
            os.utime(os.path.join(d, f), (old, old))
    os.utime(tmp_path / "1min" / "A.csv")  # just written: may still grow
    assert columnar.pending(
        str(tmp_path), today, os.path.getmtime(tmp_path / "1min" / "A.csv") + 3600
    ) == ["1min/A.csv", "book/2026-12-01/A.csv"]
    assert columnar.pending(
        str(tmp_path), today, os.path.getmtime(tmp_path / "1min" / "A.csv") + 1
    ) == ["book/2026-12-01/A.csv"]


def test_ragged_file_stays_csv_and_low_memory_stops(tmp_path):
    _write(str(tmp_path / "r" / "bad.csv"), ["a", "b"], [["1"]])
    _write(str(tmp_path / "r" / "ok.csv"), ["a"], [["1"]])
    for n in ("bad.csv", "ok.csv"):
        os.utime(tmp_path / "r" / n, (1, 1))

    def no_endless_wait(seconds):
        raise AssertionError("waited instead of stopping")

    stopped = columnar.convert_finished(
        str(tmp_path), "2026-12-02", free=lambda: 20, sleep=no_endless_wait
    )
    assert stopped["stopped"] and stopped["converted"] == 0
    waits = iter([35, 50])
    done = columnar.convert_finished(
        str(tmp_path), "2026-12-02", free=lambda: next(waits), sleep=lambda s: None
    )
    assert done["converted"] == 1 and done["refused"] == ["r/bad.csv"]
    assert sorted(os.listdir(tmp_path / "r")) == ["bad.csv", "ok.parquet"]


def test_saving_bars_never_replaces_an_unconverted_csv(tmp_path):
    _write(
        str(tmp_path / "1min" / "AAA.csv"),
        ["date", "open", "high", "low", "close", "volume"],
        [["2026-12-01 09:30:00-05:00", "1", "2", "0.5", "1.5", "100"]],
    )
    bar = {
        "date": "2026-12-01 09:31:00-05:00",
        "open": 1,
        "high": 2,
        "low": 0.5,
        "close": 1.5,
        "volume": 1,
    }
    with pytest.raises(columnar.UnconvertedCSV):  # its rows would be lost: refused
        DataStore(str(tmp_path)).save("AAA", [bar])
    assert os.listdir(tmp_path / "1min") == ["AAA.csv"]  # untouched
    columnar.convert_in_place(str(tmp_path / "1min" / "AAA.csv"))
    assert DataStore(str(tmp_path)).save("AAA", [bar]) == 2  # merged with the converted bars
    assert os.listdir(tmp_path / "1min") == ["AAA.parquet"]


def test_backtest_service_reads_the_span_of_a_parquet_bar_file(tmp_path):
    from app.services.algos.backtest_service import _first_last_day

    p = _write(
        str(tmp_path / "AAA.csv"),
        ["date", "open", "high", "low", "close", "volume"],
        [
            ["2026-11-30 04:00:00-05:00", "1", "1", "1", "1", "1"],
            ["2026-12-01 15:59:00-05:00", "1", "1", "1", "1", "1"],
        ],
    )
    want = ("2026-11-30", "2026-12-01", "04:00")
    columnar.convert_in_place(p)
    assert _first_last_day(p) == want
    assert _first_last_day(str(tmp_path / "missing.csv")) is None
