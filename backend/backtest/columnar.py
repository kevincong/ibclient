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


class UnconvertedCSV(ValueError):
    """A data file that is still a CSV where only Parquet is read (not a recording): reading past it would
    silently miss its rows, and a writer would replace them. Not an OSError on purpose: readers that treat a
    missing file as "no rows" (``except OSError``) must not swallow it."""

    def __init__(self, path: str) -> None:
        super().__init__(
            f"{path} is a CSV: data is read from Parquet only. Convert it first (from backend/):"
            f" python -c 'from backtest import columnar; columnar.convert_in_place(\"{path}\")'"
        )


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


# --- reading and writing the data files -------------------------------------------------------------------
# A data file is named by its CSV path (``<dir>/<name>.csv``) and stored as ``<name>.parquet``. Data is read
# from Parquet only, except a recording (``recording=True``, or any file under a folder the data catalogue lists as a
# recording: books, quotes, scans, ticks ...): the recorders append a CSV for the day they record, which stays a CSV
# until the nightly ``backtest data --parquet``.


def parquet_path(path: str) -> str:
    """``<name>.parquet`` for ``<name>.csv``."""
    return path[: -len(".csv")] + ".parquet" if path.endswith(".csv") else path


BACKEND = os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))
)  # the catalogue's paths are relative to it


def is_recording(path: str) -> bool:
    """Whether ``path`` lies under a folder the data catalogue (``backtest/datasets.py``) lists as a
    recording, so a reader that forgot ``recording=True`` still reads a day not yet converted (12-15 / 12-16:
    an exit replay and a readiness check failed on the evening's CSVs). Paths outside backend/ (tests' temp
    folders) aren't."""
    from backtest import datasets

    rel = os.path.relpath(os.path.abspath(path), BACKEND)
    if rel.startswith(".."):
        return False
    parts = rel.split(os.sep)
    for n in range(1, len(parts) + 1):  # the top-level item first, as the catalogue classifies them
        entry = datasets.classify("/".join(parts[:n]))
        if entry is not None:
            return entry.tier == "recording"
    return False


def stored(path: str, recording: bool = False) -> str | None:
    """The file holding ``<name>.csv``'s rows: its Parquet; for a recording, else the CSV not yet converted;
    else None."""
    pq_path = parquet_path(path)
    if os.path.exists(pq_path):
        return pq_path
    if os.path.exists(path):
        if not (recording or is_recording(path)):
            raise UnconvertedCSV(path)
        return path
    return None


def exists(path: str, recording: bool = False) -> bool:
    return stored(path, recording) is not None


def names(folder: str, recording: bool = False) -> list[str]:
    """The data files in ``folder`` as CSV names (``<name>.csv``), sorted: the Parquet files, and for a
    recording folder also the CSVs not yet converted."""
    try:
        files = os.listdir(folder)
    except FileNotFoundError:
        return []
    out = {
        f for f in files if f.endswith(".csv") and not f.endswith(".writing.csv")
    }  # not write_rows' temp file
    if out and not (recording or is_recording(folder)):
        raise UnconvertedCSV(os.path.join(folder, sorted(out)[0]))
    out |= {
        f[: -len(".parquet")] + ".csv"
        for f in files
        if f.endswith(".parquet") and not f.endswith(".tmp.parquet")
    }
    return sorted(out)


def _text(v) -> str:
    """A Parquet value as the CSV reader gives a cell: "" for null, the text, the integer, the float's repr."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return str(v) if isinstance(v, int) else repr(float(v))


def dict_rows(path: str, recording: bool = False) -> Iterator[dict[str, str]]:
    """The rows of ``<name>.csv`` as ``csv.DictReader`` gives them (every value text, empty = ""), read from
    its Parquet (a recording not yet converted: from its CSV). A number reads back in its canonical spelling
    (``102`` may come back as ``102.0``): the same value. Raises FileNotFoundError when there is no such file,
    as ``open`` does."""
    src = stored(path, recording)
    if src is None:
        raise FileNotFoundError(path)
    if src.endswith(".parquet"):
        import pyarrow.parquet as pq

        f = pq.ParquetFile(src)
        header = f.schema_arrow.names
        for batch in f.iter_batches(batch_size=BLOCK_ROWS):
            cols = [batch.column(j).to_pylist() for j in range(batch.num_columns)]
            for i in range(batch.num_rows):
                yield {h: _text(c[i]) for h, c in zip(header, cols, strict=True)}
        return
    with open(src, newline="") as f:
        yield from csv.DictReader(f)


def write_rows(path: str, fieldnames: list[str], rows) -> str:
    """Write rows (dicts) as ``<name>.parquet`` through ``convert`` (so typed and checked like a converted
    CSV), replacing the file's earlier form; returns the Parquet path."""
    tmp_csv = path[: -len(".csv")] + ".writing.csv"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    try:
        with open(tmp_csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        out = convert(tmp_csv, parquet_path(path))["dst"]
    finally:
        if os.path.exists(tmp_csv):
            os.remove(tmp_csv)
    if os.path.exists(path):
        os.remove(path)  # the CSV it replaces
    return out


def convert_in_place(path: str) -> str:
    """Convert ``<name>.csv`` to ``<name>.parquet`` and remove the CSV once the Parquet is checked."""
    out = convert(path)["dst"]
    os.remove(path)
    return out


# --- converting the finished files ----------------------------------------------------------------------
IDLE_SECONDS = 600  # a file written to in the last 10 minutes may still be growing
SKIP_TOP = ("ticks",)  # tick days have their own converter (backtest/ticks.py)
WAIT_BELOW_FREE_PCT = (
    40  # memory: pause while free memory is under this (the Mac also runs TWS and the algos)
)
STOP_BELOW_FREE_PCT = 25
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def finished(rel: str, mtime: float, today: str, now: float) -> bool:
    """A data CSV that nothing writes to any more: no folder of its path is today's (or a later) date, and
    it was idle for IDLE_SECONDS."""
    parts = rel.split(os.sep)
    if parts[0] in SKIP_TOP or any(_DAY.match(p) and p >= today for p in parts[:-1]):
        return False
    return now - mtime >= IDLE_SECONDS


def pending(root: str, today: str, now: float) -> list[str]:
    """The finished CSVs under ``root`` (relative paths), sorted."""
    out = []
    for d, _, files in os.walk(root):
        for f in files:
            if f.endswith(".csv") and not f.endswith(".writing.csv"):
                rel = os.path.relpath(os.path.join(d, f), root)
                if finished(rel, os.path.getmtime(os.path.join(d, f)), today, now):
                    out.append(rel)
    return sorted(out)


def free_memory_pct() -> int | None:
    """macOS ``memory_pressure``'s free percentage; None where it isn't available."""
    import subprocess

    try:
        text = subprocess.run(
            ["memory_pressure"], capture_output=True, text=True, timeout=10
        ).stdout
    except OSError, subprocess.SubprocessError:
        return None
    m = re.search(r"free percentage: (\d+)", text)
    return int(m.group(1)) if m else None


def convert_finished(
    root: str, today: str, dry_run: bool = False, say=print, free=free_memory_pct, sleep=None
) -> dict:
    """Convert every finished CSV under ``root`` in place (CSV removed once its Parquet is checked), one at a
    time; waits while free memory is under WAIT_BELOW_FREE_PCT and stops under STOP_BELOW_FREE_PCT.
    A refused file (ragged) or a failed one is reported and left as it is. Returns the counts."""
    import time

    sleep = sleep or time.sleep
    todo = pending(root, today, time.time())
    done = {
        "converted": 0,
        "rows": 0,
        "refused": [],
        "failed": [],
        "pending": len(todo),
        "stopped": None,
    }
    last_check = 0.0
    for rel in todo:
        if dry_run:
            say(f"would convert {rel}")
            continue
        if time.monotonic() - last_check >= 10:
            pct = free()
            while pct is not None and pct < WAIT_BELOW_FREE_PCT:
                if pct < STOP_BELOW_FREE_PCT:
                    done["stopped"] = f"free memory {pct}% < {STOP_BELOW_FREE_PCT}% at {rel}"
                    say(f"STOPPED: {done['stopped']}")
                    return done
                sleep(30)
                pct = free()
            last_check = time.monotonic()
        path = os.path.join(root, rel)
        try:
            out = convert(path)
            os.remove(path)
            done["converted"] += 1
            done["rows"] += out["rows"]
        except RaggedCSV as e:
            done["refused"].append(rel)
            say(f"left as CSV (not a table): {e}")
        except Exception as e:
            done["failed"].append(rel)
            say(f"FAILED {rel}: {type(e).__name__}: {e}")
    return done
