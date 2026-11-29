"""Recorded tick-by-tick quotes and trades.

``algo/utils/tick_recorder.py`` polls ``/market/ticks`` for a couple of symbols
and appends every quote change and every print to
``backtest/data/ticks/<NY date>/<SYMBOL>_quotes.csv`` / ``_trades.csv``. Times
are IB's tick timestamps (epoch seconds, millisecond resolution for the
quotes; whole seconds for prints that IB stamps that way). A SPY day is a few hundred MB
as text, so ``compress`` (run by ``scripts/after_close.sh``) converts finished days: to Parquet
when pyarrow is installed (``requirements-research.txt``), else gzip. ``read`` opens any form.

Parquet layout (measured on real recorded quotes: 0.32x the size of the same data gzipped, where
a plain float Parquet is 1.4x *larger* than gzip): times as integer milliseconds, prices as
integer 1/10,000 units, both delta-encoded; sizes as integers when they all are; text columns
dictionary-encoded. Decoding divides by 1000 / 10,000, which gives the double nearest the decimal
exactly as ``float()`` of the CSV text does, and the converter verifies every value against the
CSV before the CSV is removed; a file that doesn't round-trip stays CSV and is gzipped.
"""

import contextlib
import csv
import gzip
import os
import shutil
from datetime import date, datetime

from app.core.market_calendar import NY

from . import DATA_DIR

TICK_DIR = os.path.join(DATA_DIR, "ticks")
QUOTE_FIELDS = ["ts", "bid", "ask", "bid_size", "ask_size"]
TRADE_FIELDS = ["ts", "price", "size", "exchange", "conditions", "unreported", "past_limit"]


def path(root: str, day, symbol: str, kind: str) -> str:
    return os.path.join(root, str(day), f"{symbol}_{kind}.csv")


PRICE_SCALE = 10_000
TEXT = ("exchange", "conditions")
PRICES = {"quotes": ("bid", "ask"), "trades": ("price",)}


def _read_parquet(p: str, kind: str) -> list[dict]:
    import pyarrow.parquet as pq

    t = pq.read_table(p).to_pydict()
    rows = []
    for i in range(len(t["ts_ms"])):
        row = {"ts": t["ts_ms"][i] / 1000}
        for name in QUOTE_FIELDS[1:] if kind == "quotes" else TRADE_FIELDS[1:]:
            if name in PRICES[kind]:
                row[name] = t[name + "_c"][i] / PRICE_SCALE
            elif name in TEXT:
                row[name] = t[name][i]
            else:
                row[name] = float(t[name][i])
        rows.append(row)
    return rows


def read(day, symbol: str, kind: str, root: str = TICK_DIR) -> list[dict]:
    """Rows as floats (``exchange`` / ``conditions`` stay text), oldest first;
    a torn last line is skipped."""
    fields = QUOTE_FIELDS if kind == "quotes" else TRADE_FIELDS
    text = set(TEXT)
    out = []
    p = path(root, day, symbol, kind)
    pq_path = p[: -len(".csv")] + ".parquet"
    if not os.path.exists(p) and os.path.exists(pq_path):
        return _read_parquet(pq_path, kind)
    opener = open
    if not os.path.exists(p) and os.path.exists(p + ".gz"):
        p, opener = p + ".gz", gzip.open
    try:
        with opener(p, "rt", newline="") as f:
            for row in csv.DictReader(f):
                try:
                    out.append({k: (row[k] if k in text else float(row[k])) for k in fields})
                except TypeError, ValueError, KeyError:
                    continue
    except FileNotFoundError, EOFError, gzip.BadGzipFile:
        return out
    return out


def _have_pyarrow() -> bool:
    try:
        import pyarrow  # noqa: F401
    except ImportError:
        return False
    return True


def to_parquet(src: str) -> bool:
    """Convert one CSV to ``.parquet`` next to it, verified value for value against the CSV.
    False (nothing left behind) when pyarrow is missing, a value is not finite or doesn't
    round-trip exactly, or the file can't be parsed; the caller then gzips instead."""
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.csv as pcsv
    import pyarrow.parquet as pq

    kind = "quotes" if src.endswith("_quotes.csv") else "trades"
    fields = QUOTE_FIELDS if kind == "quotes" else TRADE_FIELDS
    types = {k: pa.string() if k in TEXT else pa.float64() for k in fields}
    dst, tmp = src[: -len(".csv")] + ".parquet", src[: -len(".csv")] + ".parquet.tmp"
    try:
        t = pcsv.read_csv(
            src,
            read_options=pcsv.ReadOptions(),
            parse_options=pcsv.ParseOptions(invalid_row_handler=lambda row: "skip"),
            convert_options=pcsv.ConvertOptions(column_types=types, strings_can_be_null=False),
        )
        if t.num_rows == 0 or any(k not in t.column_names for k in fields):
            return False
        if any(not _finite(t[k]) if k not in TEXT else t[k].null_count for k in fields):
            return False
        cols, enc = {}, {}
        cols["ts_ms"] = pc.cast(pc.round(pc.multiply(t["ts"], 1000.0)), pa.int64())
        enc["ts_ms"] = "DELTA_BINARY_PACKED"
        for k in fields[1:]:
            if k in PRICES[kind]:
                cols[k + "_c"] = pc.cast(
                    pc.round(pc.multiply(t[k], float(PRICE_SCALE))), pa.int64()
                )
                enc[k + "_c"] = "DELTA_BINARY_PACKED"
            elif k in TEXT:
                cols[k] = t[k]
            else:  # sizes and flags: integers when every value is one
                whole = pc.all(pc.equal(t[k], pc.round(t[k]))).as_py()
                cols[k] = pc.cast(t[k], pa.int64()) if whole else t[k]
                if whole:
                    enc[k] = "DELTA_BINARY_PACKED"
        out = pa.table(cols)
        dict_cols = [k for k in TEXT if k in cols]
        pq.write_table(
            out,
            tmp,
            compression="zstd",
            compression_level=9,
            use_dictionary=dict_cols,
            column_encoding=enc,
            row_group_size=1_000_000,
        )
        # verify: decode the file and compare every value with the CSV's, exactly
        back = pq.read_table(tmp)
        same = pc.equal(pc.divide(pc.cast(back["ts_ms"], pa.float64()), 1000.0), t["ts"])
        ok = pc.all(same).as_py()
        for k in fields[1:]:
            if k in PRICES[kind]:
                v = pc.divide(pc.cast(back[k + "_c"], pa.float64()), float(PRICE_SCALE))
            elif k in TEXT:
                v = back[k]
            else:
                v = pc.cast(back[k], pa.float64())
            ok = ok and pc.all(pc.equal(v, t[k])).as_py()
        if back.num_rows != t.num_rows or not ok:
            os.remove(tmp)
            return False
        os.replace(tmp, dst)
        return True
    except OSError, ValueError, pa.ArrowException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        return False


def _finite(col) -> bool:
    """No nulls (arrow reads an empty field or "nan" as null, and comparisons skip nulls) and no
    NaN or infinity."""
    import pyarrow.compute as pc

    return col.null_count == 0 and bool(pc.all(pc.is_finite(col)).as_py())


def compress(root: str = TICK_DIR, before: date | None = None, fmt: str = "auto") -> int:
    """Convert the CSVs of every day folder dated before ``before`` (default today, New York):
    ``fmt`` "auto" = Parquet when pyarrow is installed (verified value for value, see the module
    doc), gzip otherwise or for a file that doesn't verify; "gzip" forces gzip. ``read`` opens
    any form. The recorder only appends to the current day, so a past day is closed. Returns
    the number of files converted; a file already converted is left alone."""
    if before is None:
        before = datetime.now(NY).date()
    done = 0
    for day in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        try:
            if date.fromisoformat(day) >= before:
                continue
        except ValueError:
            continue
        folder = os.path.join(root, day)
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".csv"):
                continue
            src, tmp = os.path.join(folder, name), os.path.join(folder, name + ".gz.tmp")
            if fmt == "auto" and _have_pyarrow() and to_parquet(src):
                os.remove(src)
                done += 1
                continue
            with open(src, "rb") as fi, gzip.open(tmp, "wb", compresslevel=6) as fo:
                shutil.copyfileobj(fi, fo)
            os.replace(tmp, src + ".gz")  # complete or absent, never half a file
            os.remove(src)
            done += 1
    return done
