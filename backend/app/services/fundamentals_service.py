"""Company figures (revenue, profit, cash, shares ...) from the SEC, for the API, the MCP server, the
algos and the backtester. No IB: IB refuses its own fundamentals without a subscription (error 10358).

Reads the table ``python -m backtest fundamentals`` keeps in ``backtest/data/fundamentals`` (rebuilt by
``scripts/after_close.sh``): ``facts.parquet``, a row per figure sorted by company, and ``index.json``,
which company a symbol belongs to and when the SEC's file is from."""

import json
import os
from datetime import date
from functools import lru_cache

from app.core import fundamentals
from app.core.errors import BadRequestError, NotFoundError
from app.core.market_calendar import now_ny

FOLDER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "backtest", "data", "fundamentals",
)  # fmt: skip
COLUMNS = ("item", "tag", "unit", "start", "end", "value", "filed", "form")
HOW = "no company figures yet: run `python -m backtest fundamentals` in backend/ (about 2 minutes)"


@lru_cache(maxsize=4)
def _index(path: str, _modified: float) -> dict:
    with open(path) as f:
        return json.load(f)


@lru_cache(maxsize=512)
def _rows(path: str, _modified: float, cik: int) -> tuple[fundamentals.Row, ...]:
    import pyarrow.parquet as pq  # lazy: most processes that import the services never read this

    table = pq.read_table(path, columns=list(COLUMNS), filters=[("cik", "=", cik)])
    return tuple(zip(*(table[c].to_pylist() for c in COLUMNS), strict=True))


class FundamentalsService:
    def __init__(self, folder: str = FOLDER) -> None:
        self.folder = folder

    def _path(self, name: str) -> tuple[str, float]:
        """A file with its time: a table rebuilt meanwhile is read anew."""
        path = os.path.join(self.folder, name)
        try:
            return path, os.stat(path).st_mtime
        except FileNotFoundError:
            raise NotFoundError(HOW) from None

    def status(self) -> dict:
        index = _index(*self._path("index.json"))
        return {k: index[k] for k in ("source_time", "built", "companies", "facts", "last_filed")}

    def get(self, symbol: str, as_of: str | None = None, quarters: int = 4) -> dict:
        """What was known about ``symbol``'s company before ``as_of`` opened (default: today)."""
        if as_of is not None:
            try:
                as_of = date.fromisoformat(as_of).isoformat()
            except ValueError:
                raise BadRequestError(f"as_of takes YYYY-MM-DD, got {as_of!r}") from None
        index = _index(*self._path("index.json"))
        plain = symbol.replace(".", "-").replace(" ", "-")  # BRK B (IB), BRK.B -> BRK-B (SEC)
        company = index["symbols"].get(plain)
        rows = _rows(*self._path("facts.parquet"), company["cik"]) if company else ()
        if not company or not rows:
            raise NotFoundError(
                f"{symbol}: no figures at the SEC (a fund, or a company listed abroad)"
            )
        day = as_of or now_ny().date().isoformat()
        got = fundamentals.known_on(rows, day, quarters)
        if got is None:
            raise NotFoundError(f"{symbol}: no figures filed before {day}")
        return {"symbol": symbol, "company": company["name"], "cik": company["cik"], **got}


fundamentals_service = FundamentalsService()
