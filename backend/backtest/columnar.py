"""Lossless CSV -> Parquet for the analytics data folders.

Analytics data is kept as Parquet (typed columns, fast column reads); a file only becomes Parquet when it
reads back with the same values as its CSV, checked cell by cell:

- column types follow the cells: ``int`` when every non-empty cell is a plain integer that a double holds
  exactly (|v| < 2**53, not ``-0``), ``float`` when every non-empty cell is a number, else ``str``; an
  empty cell is null. A number with leading zeros (``0930``) is not a number here: it stays text.
- "the same values": the CSV cell's value (``None`` / its float / its exact text, ``fingerprint``) equals
  the Parquet cell's, for every row and column, and the header is the same. ``convert`` writes a
  temporary ``<name>.tmp.parquet``, checks it against the CSV that way and only then moves it into place; if the typed
  file doesn't match it tries once more with every column as text, which always holds the CSV's cells
  exactly, and raises if even that doesn't match. The CSV is never touched.
- A file whose rows don't all have the header's number of cells can't be a table: ``convert`` refuses it
  (``RaggedCSV``) and it stays as it is.

Everything streams in blocks of rows, so memory doesn't grow with the file. Compression: zstd level 9,
text columns dictionary-encoded, as ``backtest/ticks.py``.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
from collections.abc import Iterator

csv.field_size_limit(1 << 30)

NUMBER = re.compile(
    r"^[+-]?(?:0|[1-9]\d*)(?:\.\d*)?(?:[eE][+-]?\d+)?$|^[+-]?\.\d+(?:[eE][+-]?\d+)?$|^[+-]?(?:nan|inf)$",
    re.I,
)
INTEGER = re.compile(r"^[+-]?(?:0|[1-9]\d*)$")
EXACT_INT = 2**53
BLOCK_ROWS = 100_000


class RaggedCSV(ValueError):
    """A row with more or fewer cells than the header."""


def value(cell: str) -> str | None:
    """A CSV cell's value as a comparable key: None (empty), the exact float (hex) of a number, else its text."""
    if cell == "":
        return None
    if NUMBER.match(cell):
        v = float(cell)
        return "nan" if math.isnan(v) else v.hex()
    return "s:" + cell


def _parquet_value(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, str):
        return value(v)
    f = float(v)
    return "nan" if math.isnan(f) else f.hex()


def _rows(path: str) -> Iterator[list[str]]:
    with open(path, newline="") as f:
        yield from csv.reader(f)


def column_types(path: str) -> tuple[list[str], list[str]]:
    """The header and each column's type (``int`` / ``float`` / ``str``); raises RaggedCSV."""
    rows = _rows(path)
    header = next(rows, None)
    if header is None:
        raise RaggedCSV(f"{path}: empty file")
    kinds = ["int"] * len(header)
    seen = [False] * len(header)
    for i, row in enumerate(rows, 2):
        if len(row) != len(header):
            raise RaggedCSV(f"{path}: line {i} has {len(row)} cells, the header {len(header)}")
        for j, cell in enumerate(row):
            if cell == "" or kinds[j] == "str":
                continue
            seen[j] = True
            if not NUMBER.match(cell):
                kinds[j] = "str"
            elif kinds[j] == "int" and (
                not INTEGER.match(cell) or cell == "-0" or abs(int(cell)) >= EXACT_INT
            ):
                kinds[j] = "float"  # "-0" is the float -0.0; a huge integer is beyond a double
    return header, [k if s else "str" for k, s in zip(kinds, seen, strict=True)]


def _arrow(header: list[str], kinds: list[str], block: list[list[str]]):
    import pyarrow as pa

    cols = []
    for j, kind in enumerate(kinds):
        cells = [r[j] for r in block]
        if kind == "int":
            cols.append(pa.array([int(c) if c else None for c in cells], pa.int64()))
        elif kind == "float":
            cols.append(pa.array([float(c) if c else None for c in cells], pa.float64()))
        else:
            cols.append(pa.array([c if c else None for c in cells], pa.string()))
    return pa.table(cols, names=header)


def _write(src: str, dst: str, header: list[str], kinds: list[str]) -> int:
    import pyarrow as pa
    import pyarrow.parquet as pq

    types = {"int": pa.int64(), "float": pa.float64(), "str": pa.string()}
    schema = pa.schema([(h, types[k]) for h, k in zip(header, kinds, strict=True)])
    n = 0
    with pq.ParquetWriter(dst, schema, compression="zstd", compression_level=9) as w:
        rows = _rows(src)
        next(rows)
        block: list[list[str]] = []
        for row in rows:
            block.append(row)
            if len(block) >= BLOCK_ROWS:
                w.write_table(_arrow(header, kinds, block))
                n += len(block)
                block = []
        if block or n == 0:
            w.write_table(_arrow(header, kinds, block))
            n += len(block)
    return n


def fingerprint(path: str) -> tuple[list[str], int, str]:
    """(header, rows, sha256 of every row's values) of a .csv or .parquet file, comparable across the two."""
    h = hashlib.sha256()
    n = 0
    if path.endswith(".parquet"):
        import pyarrow.parquet as pq

        f = pq.ParquetFile(path)
        header = f.schema_arrow.names
        for batch in f.iter_batches(batch_size=BLOCK_ROWS):
            cols = [batch.column(j).to_pylist() for j in range(batch.num_columns)]
            for i in range(batch.num_rows):
                h.update(json.dumps([_parquet_value(c[i]) for c in cols]).encode())
                n += 1
        return header, n, h.hexdigest()
    rows = _rows(path)
    header = next(rows, [])
    for row in rows:
        h.update(json.dumps([value(c) for c in row]).encode())
        n += 1
    return header, n, h.hexdigest()


def convert(src: str, dst: str | None = None) -> dict:
    """Write ``src`` (a .csv) as Parquet beside it (or to ``dst``) once it reads back with the same values.

    Returns ``{"dst", "rows", "kinds", "fallback"}`` (``fallback`` = written as all-text). The CSV is left
    as it is; removing it is the caller's step, after this returned."""
    dst = dst or src[:-4] + ".parquet"
    header, kinds = column_types(src)
    want = fingerprint(src)
    if not dst.endswith(".parquet"):
        raise ValueError(f"{dst}: the Parquet file's name must end in .parquet")
    tmp = dst[: -len(".parquet")] + ".tmp.parquet"
    for attempt, ks in enumerate((kinds, ["str"] * len(kinds))):
        rows = _write(src, tmp, header, ks)
        if fingerprint(tmp) == want:
            os.replace(tmp, dst)
            return {
                "dst": dst,
                "rows": rows,
                "kinds": dict(zip(header, ks, strict=True)),
                "fallback": attempt == 1,
            }
    os.remove(tmp)
    raise ValueError(f"{src}: Parquet doesn't read back the CSV's values, even as text")
