"""The data catalogue: every kind of file this platform writes, in one of four tiers.

The point is one answer to "what must be backed up, what can be re-fetched,
what can be thrown away", kept next to the code so it can't drift:

- ``recording``: irreplaceable. IB keeps no history of it (books, ticks, scanner lists,
  today's fills, the algos' journals) or the run can't be repeated. Back up every day.
- ``market``: bars and daily closes fetched from IB for research. Lost = re-fetched
  (hours of IB pacing for the big sets), so it is copied off-machine for convenience.
- ``derived``: results and reports computed from the above. Copied off-machine too.
- ``state``: pid markers, env snapshots, console and run logs, ownership ledgers. Never backed up.

``python -m backtest data`` lists what exists, by tier, with sizes, and exits 1 when
a folder or file has no entry (add one here). A test ties each data recorder in
``algo_service.ALGOS`` to a ``recording`` entry, so a new recorder can't ship without a
backup decision. ``backup_plan`` is the list of what a sync uploads (every tier but
``state``) with each item's S3 prefix; the bucket is laid out by tier at the top level::

    recordings/{data,journals,results}/<name>   irreplaceable, not sensitive
    sensitive/{data,journals,results}/<name>    irreplaceable, account data (fills, trade books)
    sensitive/memory/                           Claude's memory folder (research log, register, backlog)
    market/<name>.tar.gz                        bars and daily closes fetched from IB, one archive per set
    derived/<name>.tar.gz                       backtest and research outputs, one archive per folder

Paths are relative to ``backend/`` and use ``fnmatch`` patterns (``*`` also crosses ``/``).
"""

import contextlib
import fnmatch
import os
from dataclasses import dataclass

TIERS = {
    "recording": "irreplaceable: back up daily",
    "market": "re-fetchable from IB: copied for convenience (hours of pacing)",
    "derived": "computed from the others: copied, cheap",
    "state": "process state and logs: never backed up",
}


@dataclass(frozen=True)
class Dataset:
    path: str  # fnmatch pattern relative to backend/
    tier: str
    what: str
    regen: str = ""  # how to rebuild it (market / derived)
    sensitive: bool = False  # account numbers or fills: goes under ``sensitive/`` in the bucket
    s3: str = ""  # key prefix of a recording: ``recordings/{data,journals,results}/<name>``


def _rec(
    name: str, what: str, *, folder: str = "backtest/data", sensitive: bool = False
) -> Dataset:
    kind = {"backtest/data": "data", "algo/logs": "journals", "backtest/results": "results"}[folder]
    return Dataset(
        f"{folder}/{name}", "recording", what, sensitive=sensitive, s3=f"recordings/{kind}/{name}"
    )


def _mkt(
    name: str,
    what: str,
    regen: str = "python -m backtest fetch --data backtest/data/<name> (see the research log)",
) -> Dataset:
    return Dataset(f"backtest/data/{name}", "market", what, regen=regen.replace("<name>", name))


CATALOG: list[Dataset] = [
    # --- recordings: gone for good if lost -------------------------------------------------
    _rec("ticks", "tick-by-tick SPY / QQQ quotes and trades (tick_recorder)"),
    _rec(
        "futures_shadow",
        "what the futures trend shadow decided each day, as it decided it (algo/futures_trend_algo.py)",
    ),
    _rec(
        "agent_desk",
        "the agents' runs, what their model calls cost and what became of their forecasts (agents/journal.py)",
        sensitive=True,
    ),
    _rec(
        "news_escalation",
        "the news algo's questions to Claude, the answers and what they cost (app/services/company/news_analysis_service.py)",
        sensitive=True,
    ),
    _rec("book", "1-s Level 2 books of the scanner names (book_recorder)"),
    _rec("book_pre", "the same before the open, 07:00-09:28 (book_recorder)"),
    _rec("book_ttr", "books top_trade_rate read while trading (TTR_RECORD_BOOKS)"),
    _rec("book_ofi", "books order_flow_imbalance read while trading (OFI_RECORD_BOOKS)"),
    _rec("quotes", "5-s quotes in every session (quote_recorder)"),
    _rec("quotes_held", "1-s quotes with touch sizes of what the algos hold (quote_recorder)"),
    _rec("scans", "IB scanner snapshots (scan_recorder)"),
    _rec(
        "earnings",
        "each day's view of who reports when: IB keeps no history (backtest/sources/earnings.py)",
    ),
    _rec("scanner", "each day's scanner universe"),
    _rec("executions", "today's fills, saved nightly: IB keeps one day", sensitive=True),
    _rec("arrivals", "the quote each stock order was sent into (app/core/orders/arrivals.py)"),
    _rec(
        "stopfills", "each stock stop fill's stop level and quote (app/core/orders/stop_fills.py)"
    ),
    _rec(
        "allocator",
        "the allocator's settings, every change of them, and by day the size each algo was given and would have been",
    ),
    _rec("ib_events", "the backend's IB connection changes (app/core/ib/conn_events.py)"),
    _rec(
        "news_feed", "new news as it reached the backend, by source (app/core/company/news_feed.py)"
    ),
    _rec("news", "headline archive (IB keeps about 6 months)"),
    _rec("news8", "headline archive, 8 symbols (IB keeps about 6 months)"),
    _rec(
        "top_trade_rate_journal.csv*",
        "top_trade_rate's trade journal (fills, R, MFE / MAE)",
        folder="algo/logs",
        sensitive=True,
    ),
    _rec("top_trade_rate_rank.csv*", "each top_trade_rate scan's ranking", folder="algo/logs"),
    _rec(
        "top_trade_rate_shadow.csv*",
        "the shadow ranking beside each scan's live one (decides nothing)",
        folder="algo/logs",
    ),
    _rec("top_trade_rate_turns.csv", "warm-up A/B turns and signals", folder="algo/logs"),
    _rec(
        "option_regime.trades.json",
        "the options algo's trade book",
        folder="algo/logs",
        sensitive=True,
    ),
    _rec(
        "pairs_stat_arb.entries.json",
        "pairs entries (spread, hedge ratio at entry)",
        folder="algo/logs",
        sensitive=True,
    ),
    _rec(
        "reconcile_*.csv",
        "ORB reconcile tally (needs that day's fills)",
        folder="backtest/results",
        sensitive=True,
    ),
    # --- market data fetched from IB -------------------------------------------------------
    _mkt(
        "scans_bars",
        "bars of every recorded scanner name",
        "python -m backtest fetch --scans DAY --ext --quotes --data backtest/data/scans_bars",
    ),
    _mkt(
        "ttr_dyn",
        "bars of the names top_trade_rate ranked",
        "scripts/after_close.sh step 3 (names from algo/logs/top_trade_rate_rank.csv)",
    ),
    _mkt(
        "ttr_5s", "5-s bars of each ttr trade window", "python -m backtest exits fetch --days DAY"
    ),
    _mkt(
        "markout_5s",
        "5-s BID_ASK bars around every saved order's fill",
        "python -m backtest markout fetch --days DAY",
    ),
    _mkt(
        "short_interest",
        "FINRA's short interest counts, one file a count",
        "python -m backtest short-interest",
    ),
    _mkt(
        "fundamentals",
        "company figures by filing day, from the SEC (app/core/company/fundamentals.py)",
        "python -m backtest fundamentals",
    ),
    _mkt("l2calib", "bars of the recorded book names", "scripts/after_close.sh step 6"),
    _mkt(
        "review_bars",
        "1-min bars of traded and passed-over names (trade review)",
        "python scripts/trade_review.py DAY",
    ),
    _mkt(
        "sp500px",
        "daily adjusted bars of S&P 500 members and index-event names",
        "python -m backtest fetch --data backtest/data/sp500px --daily '20 Y' --adjusted --symbols ...",
    ),
    # --- external downloads (not IB): re-downloadable from a pinned source, but a third-party
    # repo can be rewritten or removed, and a pre-registered test must re-read the same file;
    # lost once in the 11-23 wipe while uncatalogued, so it is copied like market data
    _mkt(
        "sp500",
        "point-in-time S&P 500 membership (github.com/fja05680/sp500, MIT)",
        "download the commit in backtest/data/sp500/SOURCE.txt (components.csv, ticker_start_end.csv)",
    ),
    _mkt(
        "ff_factors",
        "Fama-French daily 5 factors + momentum (Kenneth R. French Data Library; `daily --factors`)",
        "download the library's daily 5-factor and momentum zips into ff_factors/raw (README.txt) and join"
        " them on date into factors_daily (percent per day)",
    ),
    _mkt("bars30", "30-day 1-min bars"),
    _mkt(
        "metr",
        "VGIT daily and 1-min bars (month-end Treasury algo)",
        'python -m backtest fetch --data backtest/data/metr --symbols VGIT --days 84 --daily "2 Y"',
    ),
    _mkt("orb20y", "ORB 20-name set, bars"),
    _mkt(
        "spyqqq1m",
        "SPY / QQQ regular-session 1-min bars from 2015-01 (long-history intraday studies)",
        "python -m backtest fetch --data backtest/data/spyqqq1m --symbols SPY,QQQ --days 3010"
        " (IB serves 1-min bars back to 2015; ~600 requests a symbol)",
    ),
    _mkt("orb1123", "ORB 11-23 set, bars"),
    _mkt("orb1123partial", "ORB 11-23 partial set, bars"),
    _mkt("orbtoday", "ORB reconcile bars"),
    _mkt("ext", "extended-hours bars with bid/ask"),
    _mkt("overnight", "overnight bars"),
    _mkt("auction", "closing-auction bars"),
    _mkt("audit1124", "11-24 audit set, bars"),
    _mkt("al20", "Avellaneda-Lee 20-year daily"),
    _mkt("dm*", "dual-momentum daily (raw / adjusted)"),
    _mkt("sector_adj", "sector ETFs daily, adjusted (XLB..XLY, XLRE, XLC)"),
    _mkt(
        "tsy_tlt1m",
        "TLT regular-session 1-min TRADES + BID_ASK bars from 2023-12 (intraday Treasury studies)",
        "python -m backtest fetch --data backtest/data/tsy_tlt1m --symbols TLT --days 760 --quotes",
    ),
    _mkt("tsy_*", "Treasury ETF daily (raw / adjusted)"),
    _mkt(
        "svxy_adj",
        "SVXY / BIL / SPY daily, adjusted",
        "python -m backtest fetch --data backtest/data/svxy_adj --symbols SVXY,BIL,SPY --days 1"
        " --daily '15 Y' --adjusted",
    ),
    _mkt(
        "vix",
        "CBOE VIX / VIX3M / VIX9D daily closes (signals; not tradable)",
        "python -m backtest fetch --data backtest/data/vix --daily '20 Y' --index VIX,VIX3M,VIX9D",
    ),
    _mkt("pairs20_*", "pairs daily (raw / adjusted)"),
    _mkt("rsi*", "RSI pullback daily"),
    _mkt("soxl_*", "SOXL / SOXS bars"),
    _mkt("optvol", "option volume probes"),
    _mkt(
        "optregime",
        "daily bars of SPY / QQQ / GLD / TLT and their implied-volatility indexes, CBOE's PUT index (Yahoo)",
        "python research/judges/option_regime_judge.py --stage fetch",
    ),
    _mkt(
        "futures",
        "futures daily bars per contract + each market's back-adjusted series (futures_data.py); IB "
        "drops an expired contract's bars after ~2 years, so the folder can't be fully re-fetched",
        "python -m backtest fetch --futures MES,M2K,10Y,2YY,MGC,SIL,MCL,M6E,M6A",
    ),
    _mkt(
        "futures_databento",
        "bought CME history (futures_vendor.py), licensed to its buyer: never publish it",
        "python -m backtest.sources.futures_vendor download ES,RTY,ZN,GC,SI,CL,6E,6A (spends Databento credit)",
    ),
    # --- derived ---------------------------------------------------------------------------
    Dataset(
        "backtest/results/*",
        "derived",
        "backtest and research outputs (the log holds the conclusions)",
        regen="re-run the script saved as results/hpass/*.py.txt or in the research log",
    ),
    Dataset(
        "backtest/data/review",
        "derived",
        "every closed trade and passed-over signal with what the stock did around it",
        regen="python scripts/trade_review.py DAY",
    ),
    # --- process state ---------------------------------------------------------------------
    Dataset(
        "backtest/data/sysmem",
        "state",
        "memory samples (memory_recorder): reported to Discord daily, deleted after 3 days",
    ),
    Dataset(
        "backtest/data/agent_inbox",
        "state",
        "news the agents still have to look at, and what they dealt with (agents/inbox.py): public "
        "filings, which can be fetched again",
    ),
    Dataset(
        "algo/logs/*",
        "state",
        "pid markers, env snapshots, console and run logs, ownership ledgers",
    ),
]


def classify(rel: str) -> Dataset | None:
    """The first entry matching ``rel`` (a path relative to backend/); recordings come first."""
    for entry in CATALOG:
        if fnmatch.fnmatch(rel, entry.path):
            return entry
    return None


def _size(path: str) -> int:
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.path.getsize(os.path.join(root, name))
    return total


def scan(backend: str) -> list[dict]:
    """Every top-level item under the three data roots with its entry (None = unclassified)."""
    rows = []
    for root in ("backtest/data", "backtest/results", "algo/logs"):
        base = os.path.join(backend, root)
        if not os.path.isdir(base):
            continue
        for name in sorted(os.listdir(base)):
            if name.startswith("."):  # .DS_Store and the like
                continue
            rel = f"{root}/{name}"
            rows.append(
                {"path": rel, "entry": classify(rel), "bytes": _size(os.path.join(base, name))}
            )
    return rows


BACKED_UP = ("recording", "market", "derived")


def s3_prefix(entry: Dataset, rel: str) -> str:
    """Where ``rel`` goes in the bucket: by tier, sensitive recordings under ``sensitive/``."""
    name = os.path.basename(rel)  # a glob entry's real file name, not its pattern
    if entry.tier == "recording":
        kind = entry.s3.split("/")[1]
        return f"{'sensitive' if entry.sensitive else 'recordings'}/{kind}/{name}"
    return f"{entry.tier}/{name}.tar.gz"  # market / derived: static sets, one archive each


def backup_plan(backend: str, include_sensitive: bool = True) -> list[tuple[str, str]]:
    """(local path relative to backend/, S3 key prefix) of everything that exists and is backed up."""
    plan = []
    for row in scan(backend):
        e = row["entry"]
        if e is None or e.tier not in BACKED_UP or (e.sensitive and not include_sensitive):
            continue
        plan.append((row["path"], s3_prefix(e, row["path"])))
    return plan


def report(backend: str) -> tuple[str, int]:
    """Text report by tier and the number of unclassified items."""
    rows = scan(backend)
    lines, unknown = [], [r for r in rows if r["entry"] is None]
    for tier, meaning in TIERS.items():
        mine = [r for r in rows if r["entry"] and r["entry"].tier == tier]
        total = sum(r["bytes"] for r in mine)
        lines.append(f"\n{tier.upper()} ({meaning}): {len(mine)} items, {total / 1e6:,.0f} MB")
        for r in sorted(mine, key=lambda r: -r["bytes"])[: 12 if tier != "recording" else 99]:
            flag = " [sensitive]" if r["entry"].sensitive else ""
            lines.append(f"  {r['bytes'] / 1e6:9,.1f} MB  {r['path']}{flag}  {r['entry'].what}")
    if unknown:
        lines.append("\nUNCLASSIFIED (add an entry to backtest/datasets.py CATALOG):")
        lines += [f"  {r['bytes'] / 1e6:9,.1f} MB  {r['path']}" for r in unknown]
    return "\n".join(lines).lstrip(), len(unknown)
