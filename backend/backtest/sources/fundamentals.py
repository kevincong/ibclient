"""Builds the table of company figures: ``python -m backtest fundamentals``.

One file from the SEC holds the reported figures of every company (1.4 GB, rebuilt every night). It is
loaded, the figures ``app/core/company/fundamentals.py`` names are kept for companies that have a symbol today,
and the big file is deleted. Nothing is loaded while the SEC's file is still the one of the last build.

The SEC asks programs to say who they are: ``SEC_USER_AGENT`` (.env.example), sent to www.sec.gov only
(redirects aren't followed). The new table replaces the old one only when it is complete: a file that
suddenly holds far fewer companies is refused.

What it can't do: companies that were delisted have no symbol any more and are left out, so a test on
past years sees the survivors only. No analyst estimates and no earnings calendar.
"""

import json
import os
import tempfile
import zipfile
from collections.abc import Callable
from datetime import datetime

import httpx

from app.core.company import fundamentals
from app.core.market_calendar import NY
from app.services.company.fundamentals_service import COLUMNS, FOLDER

SITE = "https://www.sec.gov"
SYMBOLS = "/files/company_tickers_exchange.json"
FACTS = "/Archives/edgar/daily-index/xbrl/companyfacts.zip"
ROW_GROUP = 25_000  # a company's rows are read alone: small groups, sorted by company
BLOCK = 400_000
SHRUNK = 0.9  # fewer companies than this share of the last build: something is wrong with the file


class Refused(RuntimeError):
    """The new file isn't used; the old table stays."""


def _previous(folder: str) -> dict:
    try:
        with open(os.path.join(folder, "index.json")) as f:
            return json.load(f)
    except OSError, ValueError:
        return {}


def symbols(listed: dict) -> dict[str, dict]:
    """{symbol: {cik, name}} from the SEC's list."""
    at = {name: n for n, name in enumerate(listed["fields"])}
    return {
        row[at["ticker"]].upper(): {"cik": int(row[at["cik"]]), "name": row[at["name"]]}
        for row in listed["data"]
        if row[at["ticker"]]
    }


def write_table(archive: str, ciks: set[int], out: str) -> tuple[int, int, str]:
    """facts.parquet from the SEC's zip. Returns companies, figures and the last filing day."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    text = pa.dictionary(pa.int32(), pa.string())
    types = {"value": pa.float64()}
    schema = pa.schema([("cik", pa.int64()), *((c, types.get(c, text)) for c in COLUMNS)])
    companies, figures, last, block = 0, 0, "", []

    def flush(writer):
        columns = list(zip(*block, strict=True))
        table = pa.table(
            [pa.array(c, t) for c, t in zip(columns, schema.types, strict=True)], schema
        )
        writer.write_table(table, row_group_size=ROW_GROUP)

    with zipfile.ZipFile(archive) as z, pq.ParquetWriter(out, schema, compression="zstd") as writer:
        for name in sorted(z.namelist()):  # CIK0000320193.json: sorted by company
            digits = name[3:13]
            if not digits.isdigit() or int(digits) not in ciks:
                continue
            rows = fundamentals.rows_of(json.loads(z.read(name)).get("facts") or {})
            if not rows:
                continue
            companies += 1
            figures += len(rows)
            last = max(last, max(r[6] for r in rows))
            block += [(int(digits), *r) for r in rows]
            if len(block) >= BLOCK:
                flush(writer)
                block = []
        if block:
            flush(writer)
    return companies, figures, last


def update(
    contact: str,
    folder: str = FOLDER,
    force: bool = False,
    transport: httpx.BaseTransport | None = None,
    say: Callable[[str], None] = print,
) -> bool:
    """Loads and builds when the SEC has a newer file. True when the table was replaced."""
    if not contact:
        raise Refused("SEC_USER_AGENT isn't set (.env.example): the SEC asks who is loading")
    old = _previous(folder)
    os.makedirs(folder, exist_ok=True)
    headers = {"User-Agent": contact}
    with (
        httpx.Client(base_url=SITE, headers=headers, timeout=60, transport=transport) as http,
        tempfile.TemporaryDirectory(dir=folder, prefix=".load-") as work,
    ):
        archive, table = os.path.join(work, "facts.zip"), os.path.join(work, "facts.parquet")
        with http.stream("GET", FACTS) as r:
            if r.status_code != 200:
                raise Refused(f"the SEC answered {r.status_code}")
            source = r.headers.get("last-modified", "")
            if source and source == old.get("source_time") and not force:
                say(f"company figures: unchanged at the SEC since {source}")
                return False
            with open(archive, "wb") as f:
                for part in r.iter_bytes(1 << 20):
                    f.write(part)
        listed = http.get(SYMBOLS)
        if listed.status_code != 200:
            raise Refused(f"the SEC's list of symbols: {listed.status_code}")
        names = symbols(listed.json())
        try:
            companies, figures, last = write_table(
                archive, {c["cik"] for c in names.values()}, table
            )
        except (zipfile.BadZipFile, EOFError) as e:
            raise Refused(f"the SEC's file came broken: {e}") from None
        if companies < SHRUNK * old.get("companies", 1):
            raise Refused(f"only {companies} companies, {old.get('companies', 0)} before")
        index = {
            "source_time": source,
            "built": datetime.now(NY).isoformat(timespec="seconds"),
            "companies": companies,
            "facts": figures,
            "last_filed": last,
            "symbols": names,
        }
        fresh = os.path.join(work, "index.json")
        with open(fresh, "w") as f:
            json.dump(index, f)
        os.replace(table, os.path.join(folder, "facts.parquet"))
        os.replace(fresh, os.path.join(folder, "index.json"))
    say(f"company figures: {companies} companies, {figures:,} figures, filed up to {last}")
    return True
