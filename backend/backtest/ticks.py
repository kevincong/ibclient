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

Sizes are shares. Quote sizes count round lots only (100 shares up to $250, 40 up to $1,000 ...:
SPY and QQQ quote in multiples of 40), so odd-lot orders at the touch are invisible; prints
include odd lots, and IB flags every odd-lot print ``unreported`` (docs/data.md).

When a day is finished does not depend on the trading hours: files are partitioned by New York
calendar date (the recorder writes each tick to the file of its own date), so a day is closed
once that date is over and its files were idle for a few minutes (``is_closed``). That holds
for today's RTH / extended / overnight sessions and for a longer trading day (the 23-hour
sessions planned from December 2026): ticks that straddle midnight simply fill two files.
``scripts/tick_close.sh`` runs after midnight New York.
"""

import contextlib
import csv
import gzip
import os
import shutil
import time
from collections.abc import Callable, Iterator
from datetime import date, datetime
from typing import Any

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


# Parquet rows decoded per batch: memory stays a few MB however long the day (a QQQ day is ~9M
# quotes, ~5 GB as a list of dicts).
BATCH_ROWS = 65_536


def _iter_parquet(p: str, kind: str) -> Iterator[dict]:
    import pyarrow.parquet as pq

    names = QUOTE_FIELDS[1:] if kind == "quotes" else TRADE_FIELDS[1:]
    for batch in pq.ParquetFile(p).iter_batches(batch_size=BATCH_ROWS):
        t = batch.to_pydict()
        for i in range(len(t["ts_ms"])):
            row = {"ts": t["ts_ms"][i] / 1000}
            for name in names:
                if name in PRICES[kind]:
                    row[name] = t[name + "_c"][i] / PRICE_SCALE
                elif name in TEXT:
                    row[name] = t[name][i]
                else:
                    row[name] = float(t[name][i])
            yield row


def iter_rows(day, symbol: str, kind: str, root: str = TICK_DIR) -> Iterator[dict]:
    """``read``'s rows one at a time, in bounded memory: for a whole day, stream it."""
    fields = QUOTE_FIELDS if kind == "quotes" else TRADE_FIELDS
    text = set(TEXT)
    p = path(root, day, symbol, kind)
    pq_path = p[: -len(".csv")] + ".parquet"
    if not os.path.exists(p) and os.path.exists(pq_path):
        yield from _iter_parquet(pq_path, kind)
        return
    opener: Callable[..., Any] = open
    if not os.path.exists(p) and os.path.exists(p + ".gz"):
        p, opener = p + ".gz", gzip.open
    try:
        with opener(p, "rt", newline="") as f:
            for row in csv.DictReader(f):
                try:
                    yield {k: (row[k] if k in text else float(row[k])) for k in fields}
                except TypeError, ValueError, KeyError:
                    continue
    except FileNotFoundError, EOFError, gzip.BadGzipFile:
        return


def read(day, symbol: str, kind: str, root: str = TICK_DIR) -> list[dict]:
    """Rows as floats (``exchange`` / ``conditions`` stay text), oldest first;
    a torn last line is skipped. The whole day in memory: ``iter_rows`` streams it."""
    return list(iter_rows(day, symbol, kind, root))


def _have_pyarrow() -> bool:
    try:
        import pyarrow  # noqa: F401
    except ImportError:
        return False
    return True


BLOCK = 64 << 20  # bytes of CSV per chunk: memory stays bounded however long the day was
IDLE_SECONDS = 300  # a day folder is closed once nothing has been written for this long


def is_closed(folder: str, day: date, today: date, now: float | None = None) -> bool:
    """A day is closed when its New York date is over (the recorder starts the next file at
    midnight, so that date is the partition boundary) and nothing was written for IDLE_SECONDS
    (a poll that lands just after midnight can still append a tick of the day before)."""
    if day >= today:
        return False
    now = time.time() if now is None else now
    newest = max((e.stat().st_mtime for e in os.scandir(folder) if e.is_file()), default=0.0)
    return now - newest >= IDLE_SECONDS


def _csv_stream(src: str, kind: str):
    import pyarrow as pa
    import pyarrow.csv as pcsv

    fields = QUOTE_FIELDS if kind == "quotes" else TRADE_FIELDS
    return pcsv.open_csv(
        src,
        read_options=pcsv.ReadOptions(block_size=BLOCK),
        parse_options=pcsv.ParseOptions(invalid_row_handler=lambda row: "skip"),
        convert_options=pcsv.ConvertOptions(
            column_types={k: pa.string() if k in TEXT else pa.float64() for k in fields},
            strings_can_be_null=False,
        ),
    )


def _encode(t, kind: str, whole: dict):
    """The Parquet columns of one CSV chunk (see the module doc) and each column's encoding."""
    import pyarrow as pa
    import pyarrow.compute as pc

    fields = QUOTE_FIELDS if kind == "quotes" else TRADE_FIELDS
    cols = {"ts_ms": pc.cast(pc.round(pc.multiply(t["ts"], 1000.0)), pa.int64())}
    for k in fields[1:]:
        if k in PRICES[kind]:
            cols[k + "_c"] = pc.cast(pc.round(pc.multiply(t[k], float(PRICE_SCALE))), pa.int64())
        elif k in TEXT:
            cols[k] = t[k]
        else:  # sizes and flags: integers when every value of the file is one
            cols[k] = pc.cast(t[k], pa.int64()) if whole[k] else t[k]
    return pa.table(cols)


def _same(pq_chunk, csv_chunk, kind: str) -> bool:
    """Every value of a decoded Parquet chunk equals the CSV's, exactly."""
    import pyarrow as pa
    import pyarrow.compute as pc

    fields = QUOTE_FIELDS if kind == "quotes" else TRADE_FIELDS
    if pq_chunk.num_rows != csv_chunk.num_rows:
        return False
    ts = pc.divide(pc.cast(pq_chunk["ts_ms"], pa.float64()), 1000.0)
    ok = pc.all(pc.equal(ts, csv_chunk["ts"])).as_py()
    for k in fields[1:]:
        if k in PRICES[kind]:
            v = pc.divide(pc.cast(pq_chunk[k + "_c"], pa.float64()), float(PRICE_SCALE))
        elif k in TEXT:
            v = pq_chunk[k]
        else:
            v = pc.cast(pq_chunk[k], pa.float64())
        ok = ok and pc.all(pc.equal(v, csv_chunk[k])).as_py()
    return bool(ok)


def to_parquet(src: str) -> bool:
    """Convert one CSV to ``.parquet`` next to it, in chunks (bounded memory), verified value
    for value against the CSV. False (nothing left behind) when pyarrow is missing, a value is
    not finite or doesn't round-trip exactly, or the file can't be parsed; the caller then
    gzips instead. Three streaming passes: facts about the file (finite values, which size
    columns are whole numbers), write, and re-read the written file against the CSV."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    kind = "quotes" if src.endswith("_quotes.csv") else "trades"
    fields = QUOTE_FIELDS if kind == "quotes" else TRADE_FIELDS
    dst, tmp = src[: -len(".csv")] + ".parquet", src[: -len(".csv")] + ".parquet.tmp"
    sizes = [k for k in fields[1:] if k not in PRICES[kind] and k not in TEXT]
    try:
        rows, whole = 0, dict.fromkeys(sizes, True)
        for batch in _csv_stream(src, kind):
            t = pa.Table.from_batches([batch])
            if any(k not in t.column_names for k in fields):
                return False
            if any(not _finite(t[k]) if k not in TEXT else t[k].null_count for k in fields):
                return False
            rows += t.num_rows
            for k in sizes:
                whole[k] = whole[k] and _all_whole(t[k])
        if rows == 0:
            return False
        writer = None
        for batch in _csv_stream(src, kind):
            out = _encode(pa.Table.from_batches([batch]), kind, whole)
            if writer is None:
                enc = {
                    c: "DELTA_BINARY_PACKED" for c in out.column_names if out[c].type == pa.int64()
                }
                writer = pq.ParquetWriter(
                    tmp,
                    out.schema,
                    compression="zstd",
                    compression_level=9,
                    use_dictionary=[k for k in TEXT if k in out.column_names],
                    column_encoding=enc,
                )
            writer.write_table(out, row_group_size=out.num_rows)  # exactly one row group per chunk
        assert writer is not None  # rows > 0 above: at least one chunk was written
        writer.close()
        pf = pq.ParquetFile(tmp)  # the file as written, against a fresh pass over the CSV
        if pf.metadata.num_rows != rows or pf.num_row_groups == 0:
            os.remove(tmp)
            return False
        for i, batch in enumerate(_csv_stream(src, kind)):
            if not _same(pf.read_row_group(i), pa.Table.from_batches([batch]), kind):
                os.remove(tmp)
                return False
        os.replace(tmp, dst)
        return True
    except OSError, ValueError, pa.ArrowException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        return False


def _all_whole(col) -> bool:
    import pyarrow.compute as pc

    return bool(pc.all(pc.equal(col, pc.round(col))).as_py())


def _finite(col) -> bool:
    """No nulls (arrow reads an empty field or "nan" as null, and comparisons skip nulls) and no
    NaN or infinity."""
    import pyarrow.compute as pc

    return col.null_count == 0 and bool(pc.all(pc.is_finite(col)).as_py())


class _Count:
    """A write-only sink that only counts bytes (the size gzip would write)."""

    def __init__(self) -> None:
        self.n = 0

    def write(self, b) -> int:
        self.n += len(b)
        return len(b)

    def flush(self) -> None:
        pass


def gzip_size(path: str, level: int = 6) -> int:
    """Bytes ``gzip -<level>`` would make of a file, without writing one."""
    sink = _Count()
    with open(path, "rb") as fi, gzip.GzipFile(fileobj=sink, mode="wb", compresslevel=level) as fo:
        shutil.copyfileobj(fi, fo, 1 << 20)
    return sink.n


def compress(
    root: str = TICK_DIR,
    before: date | None = None,
    fmt: str = "auto",
    idle: bool | None = None,
    sizes: list[dict] | None = None,
) -> int:
    """Convert the CSVs of every closed day folder: ``fmt`` "auto" = Parquet when pyarrow is
    installed (verified value for value, see the module doc), gzip otherwise or for a file that
    doesn't verify; "gzip" forces gzip. ``read`` opens any form. A day is closed (``is_closed``)
    once its New York date is over and nothing was written for a few minutes; ``before`` (a date)
    overrides that for tests and backfills: every day before it, no idle check. Returns the
    number of files converted; a file already converted is left alone. ``sizes``, when given, gets
    one row per converted file: the CSV's bytes, what gzip -6 makes of it and what was kept (the
    Parquet or the .gz), the measure behind keeping Parquet at all (``size_report``)."""
    today = before or datetime.now(NY).date()
    check_idle = before is None if idle is None else idle
    done = 0
    for day in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        try:
            d = date.fromisoformat(day)
        except ValueError:
            continue
        folder = os.path.join(root, day)
        if d >= today or (check_idle and not is_closed(folder, d, today)):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".csv"):
                continue
            src, tmp = os.path.join(folder, name), os.path.join(folder, name + ".gz.tmp")
            row = None
            if sizes is not None:
                row = {"file": f"{day}/{name}", "csv": os.path.getsize(src), "gzip": gzip_size(src)}
                sizes.append(row)
            if fmt == "auto" and _have_pyarrow() and to_parquet(src):
                os.remove(src)
                done += 1
                if row is not None:
                    pq = src[: -len(".csv")] + ".parquet"
                    row |= {"kept": "parquet", "kept_bytes": os.path.getsize(pq)}
                continue
            with open(src, "rb") as fi, gzip.open(tmp, "wb", compresslevel=6) as fo:
                shutil.copyfileobj(fi, fo)
            os.replace(tmp, src + ".gz")  # complete or absent, never half a file
            os.remove(src)
            done += 1
            if row is not None:
                row |= {"kept": "gzip", "kept_bytes": os.path.getsize(src + ".gz")}
    return done


PARQUET_MIN_SAVING = 0.25  # PR #195: Parquet stays only if >= 25% smaller than gzip -6


def size_report(sizes: list[dict]) -> str:
    """Per file and in total: CSV, gzip -6 and the kept file, and the verdict of the PR #195 rule
    on the Parquet files (keep Parquet only when it is at least 25% smaller than gzip)."""
    if not sizes:
        return "size: no files converted"
    lines = []
    for r in sizes:
        lines.append(
            f"size: {r['file']}: csv {r['csv'] / 1e6:.1f} MB, gzip -6 {r['gzip'] / 1e6:.1f} MB, "
            f"{r.get('kept', '?')} {r.get('kept_bytes', 0) / 1e6:.1f} MB"
        )
    pq = [r for r in sizes if r.get("kept") == "parquet"]
    if pq:
        g, k = sum(r["gzip"] for r in pq), sum(r["kept_bytes"] for r in pq)
        saving = 1 - k / g if g else 0.0
        verdict = "keep Parquet" if saving >= PARQUET_MIN_SAVING else "PROPOSE gzip (rule not met)"
        lines.append(
            f"size: parquet {k / 1e6:.1f} MB vs gzip -6 {g / 1e6:.1f} MB of the same CSVs: "
            f"{saving:.0%} smaller ({len(pq)} files) -> {verdict} (rule: >= {PARQUET_MIN_SAVING:.0%})"
        )
    return "\n".join(lines)
