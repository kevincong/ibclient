"""Book recorder — saves the live Level 2 book of the top-trade-rate names.

It places no orders. It exists to answer the one question the backtester
cannot: does book imbalance predict the next move (``sim.edge``)? The
recordings are measured with ``python -m backtest edge`` (see
backend/backtest/README.md).

What it does in the regular session:

  * every REC_WATCH_SECONDS (default 300) it takes the next REC_DEPTH_LINES
    (default 3) symbols of the TOP_TRADE_RATE scanner — least recently
    recorded first, same eligibility as the top trade rate algo (price >= $5,
    exchange-listed common stock / ADR / REIT) — or of REC_SYMBOLS when set;
  * every second it reads each one's book and appends a row to
    ``backend/backtest/data/book/<date>/<SYMBOL>.csv`` (touch, imbalance and
    the five best prices per side, see ``backtest/book.py``);
  * after a symbol's turn it keeps recording its plain quote every 5 s for
    REC_FOLLOW_SECONDS (default 180), so the last reads of the turn still have
    a price to be compared with;
  * every name the scanner lists during the session is added (first seen
    first) to ``backend/backtest/data/scanner/<date>.json``, the day's
    universe for backtests of that day (merged with a list ``fetch --scanner``
    saved; not written with REC_SYMBOLS).

Before the open (REC_PRE_FROM, default 07:00, to 09:28; empty = off) it does the
same with REC_PRE_DEPTH_LINES books (default 3: no algo reads books then) into
``backend/backtest/data/book_pre/<date>/``, to test top trade rate's signal
there. IB may leave the TOP_TRADE_RATE list empty at that hour: then the names
come from HOT_BY_VOLUME (price > $5, volume > 1M, cap > $1B). The day's scanner
file is not touched. At 09:28 the lines are free for the open.

IB allows 3 concurrent depth requests per account, shared with everything
else that reads depth. Run this *instead of* the top trade rate and order
flow imbalance algos, or split the lines (e.g. TTR_DEPTH_LINES=2 and
REC_DEPTH_LINES=1): past the limit IB rejects the extra books (error 309) and
both sides get holes.

Run (backend must be up):
    python backend/algo/utils/book_recorder.py
"""

import asyncio
import json
import os
import sys

# Run as a script, only this folder is on the path: add backend/algo so the
# ``utils`` package (which in turn adds backend/) can be imported.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# isort: split
from utils import (
    BACKEND_URL,
    BackendClient,
    book_imbalance,
    clock,
    make_logger,
    now_ny,
    run_algo,
    run_logger,
)
from utils import session as market_session

# isort: split
# Importable only after utils has put backend/ on the path.
from backtest import DATA_DIR, scans
from backtest.book import BOOK_DIR, PRE_BOOK_DIR, BookWriter, merge_levels

WATCH_SECONDS = int(os.environ.get("REC_WATCH_SECONDS", "300"))  # a group's depth turn
FOLLOW_SECONDS = int(os.environ.get("REC_FOLLOW_SECONDS", "180"))  # quote track after a turn
DEPTH_LINES = int(os.environ.get("REC_DEPTH_LINES", "3"))  # IB allows 3 concurrent depth requests
SYMBOLS = [s.strip().upper() for s in os.environ.get("REC_SYMBOLS", "").split(",") if s.strip()]
RECORD_DIR = os.environ.get("REC_DIR", BOOK_DIR)
PRE_FROM = os.environ.get("REC_PRE_FROM", "07:00")  # New York time; "" = no pre-market recording
PRE_UNTIL = "09:28"  # the lines are free again before the algos' first reads at 09:30
PRE_DEPTH_LINES = int(os.environ.get("REC_PRE_DEPTH_LINES", "3"))
PRE_DIR = os.environ.get("REC_PRE_DIR", PRE_BOOK_DIR)
SCANNER_DIR = os.environ.get("REC_SCANNER_DIR", os.path.join(DATA_DIR, "scanner"))
DEPTH_POLL_SECONDS = 1.0
FOLLOW_POLL_SECONDS = 5.0
PAUSED_RETRY_SECONDS = 30
STATUS_SECONDS = 600  # how often a progress line is logged while nothing changes

# The book as the top trade rate algo reads it (keep in step with it).
DEPTH_ROWS = 10  # rows per side; SMART depth repeats a price per exchange
DEPTH_LEVELS = 5  # distinct prices per side that count
LEVEL_DECAY = 0.6
MIN_PRICE = 2.0
ALLOWED_STOCK_TYPES = {"COMMON", "ADR", "REIT", "ETF"}
EXCLUDED_EXCHANGES = {"PINK", "OTC", "OTCBB", "GREY"}
DEPTH_USERS = ("top_trade_rate", "order_flow_imbalance")  # algos that also hold depth lines

log = make_logger("book_recorder")


def period() -> str | None:
    """What is recorded now: "RTH", "PRE" (REC_PRE_FROM to PRE_UNTIL) or None."""
    now = now_ny()
    session = market_session(now)
    if session == "RTH":
        return "RTH"
    if session == "EXT" and PRE_FROM and PRE_FROM <= f"{now:%H:%M}" < PRE_UNTIL:
        return "PRE"
    return None


def turn_seconds() -> float:
    """A group's turn: WATCH_SECONDS, cut at PRE_UNTIL before the open."""
    if period() != "PRE":
        return WATCH_SECONDS
    now = now_ny()
    end = now.replace(hour=int(PRE_UNTIL[:2]), minute=int(PRE_UNTIL[3:]), second=0, microsecond=0)
    return min(WATCH_SECONDS, max(1.0, (end - now).total_seconds()))


class BookRecorder:
    def __init__(self) -> None:
        # owner only names its reads on /market/depth/active (it places no orders, keeps no ledger)
        self.backend = BackendClient(log=log, owner="book_recorder", ledger=False)
        self.writer = BookWriter(RECORD_DIR)
        self.pre_writer = BookWriter(PRE_DIR)
        self.period: str | None = None  # the period the current turn belongs to
        self.watching: list[str] = []
        self.following: dict[str, float] = {}  # symbol -> clock time its quote track ends
        self._last_watched: dict[str, float] = {}
        self._eligible: dict[str, bool] = {}  # contract check, once per symbol
        self._failures: dict[str, int] = {}
        self._running = False
        self._paused: str | None = None
        self._status_at = 0.0
        self._scanner_day = None
        self._scanner_seen: list[str] = []  # the day's scanner names, first seen first

    async def close(self) -> None:
        self.writer.close()
        self.pre_writer.close()
        await self.backend.aclose()

    async def flatten_owned(self) -> None:
        """Nothing to close: the recorder never trades."""

    # --- what to record ---

    async def _candidates(self) -> list[str]:
        if SYMBOLS:
            return SYMBOLS
        data = await self.backend.get("/watchlist/top-trade-rate", params={"limit": 20})
        if not data or not data.get("success"):
            return []
        symbols = list(dict.fromkeys(data["data"].get("symbols", [])))
        if self.period == "PRE":
            return symbols or await self._hot_by_volume()
        try:
            self._save_scanner(symbols)
        except OSError as e:
            log(f"could not save the scanner list: {e}")
        return symbols

    async def _hot_by_volume(self) -> list[str]:
        data = await self.backend.get(
            "/watchlist/scan/HOT_BY_VOLUME", params={**scans.CORE, "limit": 20}
        )
        return (data["data"].get("symbols") or []) if data and data.get("success") else []

    def _save_scanner(self, symbols: list[str]) -> None:
        """Add the names not saved yet to today's scanner file (the backtester's
        universe for this day). Names already there, e.g. from ``fetch
        --scanner``, are kept in their order."""
        day = now_ny().date()
        path = os.path.join(SCANNER_DIR, f"{day}.json")
        if day != self._scanner_day:
            self._scanner_day = day
            try:
                with open(path) as f:
                    saved = json.load(f)
                self._scanner_seen = [s for s in saved if isinstance(s, str)]
            except OSError, ValueError:
                self._scanner_seen = []
        new = [s for s in symbols if s not in self._scanner_seen]
        if not new:
            return
        self._scanner_seen += new
        os.makedirs(SCANNER_DIR, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(self._scanner_seen, f, indent=1)
        os.replace(tmp, path)  # a reader never sees half a file

    async def _is_eligible(self, symbol: str) -> bool:
        """The top trade rate algo's universe; a fixed REC_SYMBOLS list is taken as is."""
        if SYMBOLS:
            return True
        if symbol not in self._eligible:
            info = await self.backend.contract_info(symbol)
            if info is None:
                return False  # ask again next turn
            kind, venue = info.get("stockType"), info.get("primaryExchange")
            self._eligible[symbol] = (
                not kind or kind in ALLOWED_STOCK_TYPES
            ) and venue not in EXCLUDED_EXCHANGES
        if not self._eligible[symbol]:
            return False
        price = await self.backend.price(symbol)
        return price is not None and price >= MIN_PRICE

    def _pause(self, reason: str | None) -> None:
        if reason != self._paused:
            log(f"paused: {reason}" if reason else "recording again")
            self._paused = reason
        if reason:
            self._set_watching([])

    def _set_watching(self, symbols: list[str]) -> None:
        """Symbols leaving the depth turn keep a quote track for a while."""
        until = clock.monotonic() + FOLLOW_SECONDS
        for symbol in self.watching:
            if symbol not in symbols:
                self.following[symbol] = until
        for symbol in symbols:
            self.following.pop(symbol, None)
        self.watching = symbols

    async def refresh_watch(self) -> None:
        now_in = period()
        if now_in != self.period:  # nothing carries over: each period has its own files
            self._set_watching([])
            self.following = {}
            self.period = now_in
        if now_in is None:
            self._pause("outside the regular session")
            return
        if not await self.backend.market_data_live():
            self._pause("market data is not live (or the backend is unreachable)")
            return
        self._pause(None)
        candidates = await self._candidates()
        # Least recently recorded first; the sort is stable, so scanner rank breaks ties.
        candidates.sort(key=lambda s: self._last_watched.get(s, 0.0))
        chosen: list[str] = []
        for symbol in candidates:
            if len(chosen) >= (PRE_DEPTH_LINES if now_in == "PRE" else DEPTH_LINES):
                break
            if await self._is_eligible(symbol):
                self._last_watched[symbol] = clock.monotonic()
                chosen.append(symbol)
        changed = chosen != self.watching
        self._set_watching(chosen)
        if changed or clock.monotonic() - self._status_at >= STATUS_SECONDS:
            self._status_at = clock.monotonic()
            log(
                f"recording depth{' before the open' if now_in == 'PRE' else ''}: "
                f"{', '.join(chosen) or '(none)'} | candidates {len(candidates)} | "
                f"rows saved {self.writer.rows + self.pre_writer.rows}"
            )

    # --- recording ---

    async def poll_depth(self) -> None:
        symbols = list(self.watching)
        if not symbols or period() != self.period:
            return  # the turn's period is over: its last reads would go to the wrong file
        writer = self.pre_writer if self.period == "PRE" else self.writer
        books = await asyncio.gather(
            *(self.backend.depth(s, DEPTH_ROWS, quiet=True) for s in symbols)
        )
        now = now_ny()
        for symbol, book in zip(symbols, books, strict=True):
            raw_bids, raw_asks = (book or {}).get("bids"), (book or {}).get("asks")
            imbalance = book_imbalance(raw_bids, raw_asks, DEPTH_LEVELS, LEVEL_DECAY)
            if imbalance is None:  # empty, one-sided or crossed: nothing to learn from
                self._failures[symbol] = self._failures.get(symbol, 0) + 1
                if self._failures[symbol] == 30:
                    log(
                        f"[{symbol}] no usable depth for 30 reads (depth subscription? "
                        "more than 3 depth lines in use?)"
                    )
                continue
            self._failures[symbol] = 0
            bids = merge_levels(raw_bids, True, DEPTH_LEVELS)
            asks = merge_levels(raw_asks, False, DEPTH_LEVELS)
            writer.write(
                now.date(), symbol, now.timestamp(), bids[0][0], asks[0][0], imbalance, bids, asks
            )

    async def poll_followed(self) -> None:
        cutoff = clock.monotonic()
        self.following = {s: until for s, until in self.following.items() if until > cutoff}
        symbols = list(self.following)
        if not symbols or period() is None or period() != self.period:
            return
        writer = self.pre_writer if self.period == "PRE" else self.writer
        quotes = await asyncio.gather(*(self.backend.quote(s) for s in symbols))
        now = now_ny()
        for symbol, quote in zip(symbols, quotes, strict=True):
            bid, ask = (quote or {}).get("bid"), (quote or {}).get("ask")
            if quote and quote.get("live") and bid and ask and 0 < bid < ask:
                writer.write(now.date(), symbol, now.timestamp(), bid, ask)

    # --- main loops ---

    async def _loop(self, step, seconds: float, name: str) -> None:
        while self._running:
            try:
                await step()
            except Exception as e:
                log(f"{name} loop error: {e}")
            await asyncio.sleep(seconds)

    async def _scan_loop(self) -> None:
        while self._running:
            try:
                await self.refresh_watch()
            except Exception as e:
                log(f"scan loop error: {e}")
            # While paused, look again soon so recording starts with the session.
            await asyncio.sleep(PAUSED_RETRY_SECONDS if self._paused else turn_seconds())

    async def run(self) -> None:
        self._running = True
        source = f"symbols {','.join(SYMBOLS)}" if SYMBOLS else "top-trade-rate scanner"
        log(
            f"recorder running via {BACKEND_URL} | {source} | depth_lines={DEPTH_LINES} "
            f"turn={WATCH_SECONDS}s follow={FOLLOW_SECONDS}s | saving to {RECORD_DIR}"
        )
        others = [k for k in DEPTH_USERS if os.path.exists(run_logger.pid_path(k))]
        if others:
            log(
                f"warning: {', '.join(others)} also reads depth and IB allows 3 books at "
                "once; expect holes unless the lines are split (see this file's docstring)"
            )
        await asyncio.gather(
            self._scan_loop(),
            self._loop(self.poll_depth, DEPTH_POLL_SECONDS, "depth"),
            self._loop(self.poll_followed, FOLLOW_POLL_SECONDS, "quote"),
        )


def main() -> None:
    run_algo(BookRecorder(), log)


if __name__ == "__main__":
    main()
