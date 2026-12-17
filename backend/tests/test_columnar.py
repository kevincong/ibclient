"""backtest.columnar: a CSV becomes Parquet only when every value reads back the same."""

import pyarrow.parquet as pq
import pytest
from backtest import columnar


def _csv(tmp_path, text, name="f.csv"):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def test_types_and_values_round_trip(tmp_path):
    src = _csv(
        tmp_path,
        "ts,slot,rank,bid,sym,flag,empty,mixed,neg0,big\n"
        "1796151068.141,0930,0,32.12,AAA,True,,5,-0,9007199254740993\n"
        "1796151069.5,0931,-3,102,BBB,False,,x,1,1\n"
        "1796151070,1000,7,nan,,True,,,2,2\n",
    )
    out = columnar.convert(src)
    assert out["kinds"] == {
        "ts": "float", "slot": "str", "rank": "int", "bid": "float", "sym": "str", "flag": "str",
        "empty": "str", "mixed": "str", "neg0": "float", "big": "float",
    }  # fmt: skip
    assert out["rows"] == 3 and not out["fallback"]
    t = pq.read_table(out["dst"]).to_pydict()
    assert t["slot"] == ["0930", "0931", "1000"]  # leading zeros stay text
    assert t["rank"] == [0, -3, 7] and t["sym"] == ["AAA", "BBB", None] and t["empty"] == [None] * 3
    assert str(t["neg0"][0]) == "-0.0" and t["bid"][1] == 102.0
    assert columnar.fingerprint(src) == columnar.fingerprint(out["dst"])


def test_fingerprint_sees_every_kind_of_mistake(tmp_path):
    base = columnar.fingerprint(_csv(tmp_path, "a,b\n0930,102\n1,\n", "base.csv"))
    same = columnar.fingerprint(_csv(tmp_path, "a,b\n0930,102.0\n1,\n", "same.csv"))
    assert same == base  # the same value written differently
    for name, text in {
        "dropped": "a,b\n0930,102\n",
        "leading_zero": "a,b\n930,102\n1,\n",
        "tiny": "a,b\n0930,102.0000000001\n1,\n",
        "empty_vs_zero": "a,b\n0930,102\n1,0\n",
        "swapped": "b,a\n102,0930\n,1\n",
    }.items():
        assert columnar.fingerprint(_csv(tmp_path, text, name + ".csv")) != base, name


def test_a_ragged_file_is_refused_and_left_alone(tmp_path):
    src = _csv(tmp_path, "a,b\n1,2\n3\n")
    with pytest.raises(columnar.RaggedCSV):
        columnar.convert(src)
    assert (
        not (tmp_path / "f.parquet").exists()
        and (tmp_path / "f.csv").read_text() == "a,b\n1,2\n3\n"
    )


def test_a_typed_file_that_does_not_read_back_falls_back_to_text(tmp_path, monkeypatch):
    src = _csv(tmp_path, "a,b\n1,2.5\n3,4\n")
    real = columnar._arrow

    def lossy(header, kinds, block):  # a typed write that loses a value
        if kinds != ["str", "str"]:
            block = [[c if c != "2.5" else "2.4" for c in r] for r in block]
        return real(header, kinds, block)

    monkeypatch.setattr(columnar, "_arrow", lossy)
    out = columnar.convert(src)
    assert out["fallback"] and out["kinds"] == {"a": "str", "b": "str"}
    assert columnar.fingerprint(src) == columnar.fingerprint(out["dst"])
    assert not (tmp_path / "f.tmp.parquet").exists()


def test_nothing_is_written_when_even_text_does_not_read_back(tmp_path, monkeypatch):
    src = _csv(tmp_path, "a\n1\n")
    monkeypatch.setattr(columnar, "fingerprint", lambda p: (p, 0, ""))  # never equal
    with pytest.raises(ValueError, match="read back"):
        columnar.convert(src)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["f.csv"]


def test_a_header_only_file_and_large_files_stream_in_blocks(tmp_path, monkeypatch):
    empty = columnar.convert(_csv(tmp_path, "a,b\n", "e.csv"))
    assert empty["rows"] == 0 and pq.read_table(empty["dst"]).column_names == ["a", "b"]
    monkeypatch.setattr(columnar, "BLOCK_ROWS", 3)
    src = _csv(tmp_path, "i,x\n" + "".join(f"{i},{i / 7}\n" for i in range(10)), "big.csv")
    out = columnar.convert(src)
    assert out["rows"] == 10 and pq.ParquetFile(out["dst"]).metadata.num_row_groups == 4
    assert columnar.fingerprint(src) == columnar.fingerprint(out["dst"])


def test_a_catalogued_recording_reads_its_open_day_csv(tmp_path, monkeypatch):
    """A file under a folder the data catalogue lists as a recording reads from its CSV before the nightly
    conversion, even when the reader forgot ``recording=True`` (an exit replay and a readiness check both
    failed on an evening's quotes / books); every other data folder stays Parquet-only."""
    monkeypatch.setattr(columnar, "BACKEND", str(tmp_path), raising=False)
    rec = tmp_path / "backtest" / "data" / "quotes_held" / "2026-12-16"
    mkt = tmp_path / "backtest" / "data" / "scans_bars" / "2026-12-16"
    for d in (rec, mkt):
        d.mkdir(parents=True)
        (d / "ABC.csv").write_text("ts,bid\n1,10.0\n")
    assert [r["bid"] for r in columnar.dict_rows(str(rec / "ABC.csv"))] == ["10.0"]
    assert columnar.names(str(rec)) == ["ABC.csv"]
    with pytest.raises(columnar.UnconvertedCSV):
        list(columnar.dict_rows(str(mkt / "ABC.csv")))
    with pytest.raises(columnar.UnconvertedCSV):
        columnar.names(str(mkt))
    assert not columnar.is_recording(str(tmp_path.parent / "elsewhere" / "quotes_held" / "x.csv"))
