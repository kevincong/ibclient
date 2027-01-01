"""Order flow algo: two rules, one runs (``OFI_RULE``; both are flat by the close).

``OFI_RULE=turn`` (default since 2026-12-28): with a large day that turns against yesterday's direction. The order
book over seconds never paid for its trades (about -$2.50 each on paper, ~12 a day). A research team then
asked whether buying and selling pressure in SOXX, read from price and volume by the minute, lasts longer. Volume
said nothing. What did last until the close: a large move against the way yesterday went.

  * every 5 minutes from 10:30 to 15:00 (moved with an early close), on 1-minute RTH bars
  * ENTER with today's direction, long or short, when the price is more than 0.6 mean daily ranges from
    yesterday's close, yesterday went less than 0.3 ranges that way, and the last 10 minutes went
    against it by more than 0.06 ranges (a pause); one trade a day, $5,000
  * STOP at yesterday's close, resting at the broker from the first fill, never moved
  * out 5 minutes before the close

SOXX before / after costs of ~4 bp, bp a trade, out in the closing auction: +37 / +33 on the days it was found on
(2019-01..2023-06), +21 / +17 on 2023-07..2024-11, +19 / +15 on 2024-12..2026-12, days not looked at before. It weakens:
2026 lost, and five days made all of the last two years' gain. About 80 trades a year. Needs no Level 2 line.

``OFI_RULE=book``: the old rule, a Level 2 order-flow imbalance scalper.

The microstructure signal HFT desks actually trade: Cont, Kukanov & Stoikov
(J. Financial Econometrics 2014) showed short-horizon price changes are
driven almost linearly by the imbalance between resting bid and ask depth,
and Stoikov's microprice makes the same information a fair-value estimate
sitting between the quotes. When the visible book is persistently
buy-imbalanced, the next tick is more likely up — the edge is a few basis
points and decays in seconds-to-minutes, so this is a tight-loop scalper.

Signal, sampled from the Level 2 book every POLL_SECONDS:
  * depth-weighted imbalance I = (B - A) / (B + A) over the top DEPTH_ROWS
    levels, each level geometrically down-weighted (the touch matters most)
  * microprice tilt: (bid*askSize + ask*bidSize)/(bidSize+askSize) vs mid
  * ENTER long when the rolling window is persistently buy-imbalanced
    (mean >= ENTER_IMBALANCE, current still positive) AND the microprice
    leans above mid — one-sided depth that the touch already confirms
  * EXIT on a small profit target, a software stop, imbalance flipping
    bearish (the signal reversing IS the exit), or a time stop; a resting
    broker stop backstops a crash/disconnect

Requires an IBKR Level 2 market-depth subscription on the backend's account
(NYSE ArcaBook or Nasdaq TotalView; "deep book" data) — without one
/market/depth returns errors and this algo just idles. Economics are honest
scalping economics: gross edge per trade is small, so notional must be large
enough that the target clears two commissions (defaults assume ~$1/order;
see OFI_NOTIONAL). RTH only, long only, flat by 15:50.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP.

Run (backend must be up):
    python backend/algo/turn_day_algo.py
"""

import asyncio
import os
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from utils import (
    BACKEND_URL,
    BackendClient,
    close_shifted,
    fills,
    is_rth,
    is_trading_day,
    make_logger,
    now_ny,
    order_work,
    run_algo,
)
from utils.client import DEAD_ORDER_STATES

# The rule: "turn" or "book" (see the top of the file)
RULE = os.environ.get("OFI_RULE", "turn")
if RULE not in ("turn", "book"):
    raise ValueError(f"OFI_RULE={RULE!r}: turn or book")

# turn. Lengths in mean daily ranges (true range over the close before, RANGE_DAYS sessions).
CYCLE_SECONDS = 10
RANGE_DAYS = 14
FAR = 0.6  # today's move from yesterday's close
YESTERDAY = 0.3  # yesterday's move the same way, at most
DIP = 0.06  # the pause: the last DIP_MINUTES went against today
DIP_MINUTES = 10
FIRST_LOOK, LAST_LOOK, LEAVE_AT = time(10, 30), time(15, 0), time(15, 55)
LOOK_MINUTES = 5
LOOK_DELAY_SECONDS = 3  # the minute that has just ended is final by then
LOOK_WINDOW_SECONDS = 90  # a look that can't be read by then is skipped
TURN_MAX_SPREAD_PCT = 0.001  # skip entries when spread/mid > 0.1% (SOXX: 0.02% usually)
BLIND_BUFFER_PCT = 0.002  # an exit without a live bid / ask
MOST_BUFFER_PCT = 0.01  # each exit that didn't fill crosses 4 times further, up to this
LEFTOVER = "leftover"  # why a position of an earlier day is closed
LOST_STOP_PCT = 0.02  # a restart that finds its position without a stop and no better level

# The turn rule was found and tested on SOXX alone. The book rule: one or two deep-book names at
# most, since each cycle polls depth per symbol and the signal needs thick, penny-wide books.
DEFAULT_SYMBOLS = "SOXX" if RULE == "turn" else "SPY"
SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get("OFI_SYMBOLS", DEFAULT_SYMBOLS).split(",")
    if s.strip()
]

# Cadence / session. Skips the opening rotation (the book is theater until
# ~9:45) and stops entering before the closing auction imbalances take over.
POLL_SECONDS = 2.0
ENTRY_SETTLE_SECONDS = 15  # a fresh fill may be missing from the positions this long
ENTRY_START = time(9, 45)
ENTRY_END = time(15, 30)
FLATTEN_AT = time(15, 50)

# Signal of the book rule
DEPTH_ROWS = 5  # book levels requested per side
LEVEL_DECAY = 0.6  # weight of level i is LEVEL_DECAY**i — touch dominates
WINDOW_SAMPLES = 15  # rolling imbalance window (~30s at 2s polls)
ENTER_IMBALANCE = 0.35  # window mean must lean this hard to the bids
ENTER_LAST_MIN = 0.15  # and the latest sample must still agree
EXIT_IMBALANCE = -0.05  # window mean flipping negative exits the scalp

# Scalp risk (fractions of entry price)
TARGET_PCT = 0.0006  # +0.06%: the CKS edge horizon is seconds-to-minutes
STOP_PCT = 0.0005  # software stop, checked every poll
DISASTER_STOP_PCT = 0.003  # resting broker stop for crashes/disconnects
MAX_HOLD_SECONDS = 300  # scalp that hasn't paid in 5 min is noise

# Sizing / limits. At $5k notional the +0.06% target is ~$3 gross — enough to
# clear two ~$1 commissions; scale OFI_NOTIONAL to your commission tier.
TARGET_NOTIONAL = float(os.environ.get("OFI_NOTIONAL", "5000"))
DAILY_LOSS_LIMIT = -50.0
MAX_TRADES_PER_DAY = 40
COOLDOWN_SECONDS = 90  # after any exit, let the book re-form

# Execution
QUOTE_BUFFER_PCT = 0.0002  # cross the touch by 0.02% — books here are penny-wide
MAX_SPREAD_PCT = 0.0004  # >0.04% spread eats the whole target; skip
# Save every book read (~every 2 s) in the book recorder's format to backtest/data/book_ofi/,
# so new signals can be replayed on the real books of the symbol it trades (off in backtests).
RECORD_BOOKS = os.environ.get("OFI_RECORD_BOOKS", "0") == "1"
DEPTH_FAIL_HINT_EVERY = 150  # remind about the L2 subscription every ~5 min of failures
# A book IB hasn't changed for this long is a frozen feed, not a quiet one (the paper SOXX books it read
# 12-01..04 never stayed unchanged for more than 4 s): no entry and no imbalance read on it; an open
# scalp's checks fall back to the quote.
MAX_BOOK_AGE_S = float(os.environ.get("OFI_MAX_BOOK_AGE", "10"))
STALE_HINT_EVERY = 150  # log a run of stale books every ~5 min

log = make_logger("order_flow_imbalance")


@dataclass
class BookRead:
    bid: float
    ask: float
    imbalance: float  # depth-weighted, in [-1, 1]
    microprice: float


@dataclass
class Scalp:
    symbol: str
    shares: int
    entry_price: float
    entry_time: datetime
    hard_stop_id: int | None = None
    realized: float = 0.0  # P&L of shares already sold (stop or partial exit fills)


ORDER_REF = "algo:order_flow_imbalance"


def day_from_fills(execs: list[dict], now: datetime) -> tuple[float, int]:
    """(realized P&L before fees, scalps opened) of today (New York) from this algo's own fills:
    each symbol's sells matched FIFO against its buys of the day; an entry = one buy order. Before
    fees on purpose, as the running total counts it (the loss limit's meaning since it was set);
    what fees cost is in the scorecard. Read at startup so a restart keeps both limits."""
    buys: dict[str, deque] = {}
    pnl, orders = 0.0, set()
    mine = [
        e
        for e in execs
        if e.get("orderRef") == ORDER_REF
        and e.get("time")
        and datetime.fromisoformat(e["time"]).astimezone(now.tzinfo).date() == now.date()
    ]
    for e in sorted(mine, key=lambda e: e["time"]):
        qty, price = abs(float(e["shares"])), float(e["price"])
        lots = buys.setdefault(e["symbol"], deque())
        if e.get("side") == "BOT":
            lots.append([qty, price])
            orders.add(e.get("permId") or e.get("orderId"))
            continue
        while qty > 1e-9 and lots:  # a sell with no buy left today (an older lot): not counted
            take = min(qty, lots[0][0])
            pnl += (price - lots[0][1]) * take
            qty -= take
            lots[0][0] -= take
            if lots[0][0] <= 1e-9:
                lots.popleft()
    return pnl, len(orders)


class OrderFlowImbalanceAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="order_flow_imbalance")
        self.windows: dict[str, deque] = {s: deque(maxlen=WINDOW_SAMPLES) for s in SYMBOLS}
        self.active: dict[str, Scalp] = {}
        self.cooldowns: dict[str, datetime] = {}
        self.daily_pnl = 0.0
        self.trades_today = 0
        self._day: date | None = None
        self._depth_failures = 0
        self._stale_books = 0
        self._book_writer = None  # backtest.book.BookWriter, opened on the first recorded read
        self._record_failed = False
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- book reading ---

    async def _read_book(self, symbol: str) -> BookRead | None:
        book = await self.backend.depth(symbol, num_rows=DEPTH_ROWS)
        if not book or not book.get("bids") or not book.get("asks"):
            self._depth_failures += 1
            if self._depth_failures % DEPTH_FAIL_HINT_EVERY == 1:
                log(
                    f"[{symbol}] no depth data — is a Level 2 subscription "
                    "(ArcaBook/TotalView) active on this account?"
                )
            return None
        self._depth_failures = 0
        age = book.get("age_s")  # None: a backend (or the simulator) that doesn't report it
        if age is not None and age > MAX_BOOK_AGE_S:
            self._stale_books += 1
            if self._stale_books % STALE_HINT_EVERY == 1:
                log(f"[{symbol}] book unchanged for {age:.0f}s (frozen feed?): not trading on it")
            return None
        self._stale_books = 0

        bids, asks = book["bids"], book["asks"]
        bid_depth = sum(l["size"] * LEVEL_DECAY**i for i, l in enumerate(bids))
        ask_depth = sum(l["size"] * LEVEL_DECAY**i for i, l in enumerate(asks))
        if bid_depth + ask_depth <= 0:
            return None
        bid, ask = bids[0]["price"], asks[0]["price"]
        bid_sz, ask_sz = bids[0]["size"], asks[0]["size"]
        if bid <= 0 or ask <= bid or bid_sz + ask_sz <= 0:
            return None
        imbalance = (bid_depth - ask_depth) / (bid_depth + ask_depth)
        self._record_book(symbol, bids, asks, imbalance)
        return BookRead(
            bid=bid,
            ask=ask,
            imbalance=imbalance,
            # Stoikov microprice: big resting bid size pulls fair value toward
            # the ask (the bid is where the pressure is, the ask is where it
            # is headed).
            microprice=(bid * ask_sz + ask * bid_sz) / (bid_sz + ask_sz),
        )

    def _record_book(self, symbol: str, bids: list, asks: list, imbalance: float) -> None:
        if not RECORD_BOOKS:
            return
        from backtest.book import OFI_BOOK_DIR, BookWriter, merge_levels

        try:
            if self._book_writer is None:
                self._book_writer = BookWriter(OFI_BOOK_DIR)
            b = merge_levels(bids, True, DEPTH_ROWS)
            a = merge_levels(asks, False, DEPTH_ROWS)
            now = now_ny()
            self._book_writer.write(
                now.date(), symbol, now.timestamp(), b[0][0], a[0][0], imbalance, b, a
            )
        except Exception as e:  # a recording problem never stops trading
            if not self._record_failed:
                log(f"[{symbol}] book recording failed: {type(e).__name__}: {e}")
            self._record_failed = True

    # --- entries ---

    def _signal_long(self, symbol: str, read: BookRead) -> bool:
        window = self.windows[symbol]
        if len(window) < WINDOW_SAMPLES:
            return False
        mean_imb = sum(window) / len(window)
        mid = (read.bid + read.ask) / 2
        return (
            mean_imb >= ENTER_IMBALANCE
            and read.imbalance >= ENTER_LAST_MIN
            and read.microprice > mid
        )

    @order_work
    async def _try_enter(self, symbol: str, read: BookRead) -> None:
        if not await self.backend.market_data_live():
            return  # no new positions on delayed/frozen prices
        spread_pct = (read.ask - read.bid) / ((read.ask + read.bid) / 2)
        if spread_pct > MAX_SPREAD_PCT:
            return  # silently: at 2s cadence this would spam the log
        limit_price = round(read.ask * (1 + QUOTE_BUFFER_PCT), 2)
        shares = int(TARGET_NOTIONAL * await self.backend.size_today() // limit_price)
        if shares < 1:
            return

        mean_imb = sum(self.windows[symbol]) / len(self.windows[symbol])
        log(
            f"[{symbol}] buy pressure: imb={read.imbalance:+.2f} mean={mean_imb:+.2f} "
            f"micro>{(read.bid + read.ask) / 2:.2f}: BUY {shares} @ {limit_price:.2f}"
        )
        # Disaster stop attached to the entry (one bracket), priced off the
        # limit — the worst-case fill — since it must be set before the fill.
        disaster = round(limit_price * (1 - DISASTER_STOP_PCT), 2)
        result = await self.backend.buy_with_stop(symbol, shares, limit_price, disaster)
        filled = result["filled"] if result else 0
        if filled <= 0:
            log(f"[{symbol}] entry did not fill")
            return

        fill_price = float(result.get("avgFillPrice") or limit_price)
        stop_id = result["stopOrderId"]
        self.active[symbol] = Scalp(
            symbol=symbol,
            shares=filled,
            entry_price=fill_price,
            entry_time=now_ny(),
            hard_stop_id=stop_id,
        )
        self.trades_today += 1
        log(
            f"[{symbol}] scalp open {filled} @ {fill_price:.2f} "
            f"(target +{TARGET_PCT * 100:.2f}% stop -{STOP_PCT * 100:.2f}%)"
        )

    # --- exits ---

    @order_work
    async def _exit(self, scalp: Scalp, bid: float | None, reason: str) -> None:
        """Cancel the disaster stop, then sell what is still held at a
        bid-crossing limit. Cancel-then-place — a live SELL stop plus our SELL
        limit would over-sell. Never more than the account still holds of this
        algo's shares: a flatten-all or a close by hand may have sold them, and selling
        them again would open a short."""
        owned = await self.backend.owned_positions()
        if owned is None:
            log(f"[{scalp.symbol}] {reason} exit: positions unreadable; retried next poll")
            return
        held = int((owned.get(scalp.symbol) or {}).get("position") or 0)
        age = (now_ny() - scalp.entry_time).total_seconds()
        if held < scalp.shares and age < ENTRY_SETTLE_SECONDS:
            return  # the fill may not be in the positions yet: retried next poll
        if not await self._retire_stop(scalp):
            return
        if held < scalp.shares:
            await self._sold_elsewhere(scalp, scalp.shares - max(held, 0), bid)
            if not scalp.shares:
                return

        if bid is None:
            quote = await self.backend.quote(scalp.symbol)
            bid = quote.get("bid") if quote else None
        ref = bid or scalp.entry_price
        limit_price = round(ref * (1 - QUOTE_BUFFER_PCT), 2)
        result = await self.backend.fill_limit(scalp.symbol, "SELL", scalp.shares, limit_price)
        filled = min(scalp.shares, int(result.get("filled") or 0)) if result else 0
        exit_price = float((result or {}).get("avgFillPrice") or limit_price)
        if filled:
            self._bank(scalp, filled, exit_price)
        if scalp.shares:
            # Not flat: re-arm the disaster stop for what is left and retry next poll.
            log(f"[{scalp.symbol}] {reason} exit partial/unfilled; re-arming stop")
            disaster = round(scalp.entry_price * (1 - DISASTER_STOP_PCT), 2)
            scalp.hard_stop_id = await self.backend.place_stop(scalp.symbol, scalp.shares, disaster)
            return
        self._closed(scalp, exit_price, reason)

    async def _sold_elsewhere(self, scalp: Scalp, gone: int, bid: float | None) -> None:
        """Book ``gone`` shares someone else sold (a flatten-all, a close by hand), at an
        estimate: their fills carry another tag."""
        price = bid or scalp.entry_price
        self._bank(scalp, gone, price)
        self.backend.cap_owned(scalp.symbol, scalp.shares)
        log(f"[{scalp.symbol}] {gone} shares were sold elsewhere, ~@ {price:.2f} est.")
        if not scalp.shares:
            self._closed(scalp, price, "sold elsewhere")

    async def _retire_stop(self, scalp: Scalp) -> bool:
        """Cancel the disaster stop (confirmed) and account for anything it already sold:
        price can gap through it between two polls, and selling the full
        size after that would leave a short. False when nothing is left to
        sell (the scalp is closed out here), the cancel isn't confirmed, or the
        stop's fills can't be read (the exit is retried next poll rather than sold blind)."""
        stop_id = scalp.hard_stop_id
        if stop_id is None:
            return True
        # Its fills are final only once IB has ended it: a stop still cancelling can fill after
        # a read taken right after the cancel was sent, and the full-size sell would then short.
        outcome = await self.backend.cancel_confirmed(stop_id, scalp.symbol, scalp.shares)
        if outcome == "unknown":
            log(
                f"[{scalp.symbol}] disaster stop {stop_id} cancel not confirmed; exit retried next poll"
            )
            return False
        stop = await self.backend.order(stop_id)
        if stop is None:
            log(f"[{scalp.symbol}] can't read the disaster stop's fills; exit retried next poll")
            return False
        scalp.hard_stop_id = None
        sold = min(scalp.shares, int(stop.get("filled") or 0))
        if not sold:
            return True
        disaster = round(scalp.entry_price * (1 - DISASTER_STOP_PCT), 2)
        price = float(stop.get("avgFillPrice") or 0.0) or disaster
        self._bank(scalp, sold, price)
        if scalp.shares:
            log(f"[{scalp.symbol}] disaster stop sold {sold} @ {price:.2f}; {scalp.shares} left")
            return True
        self._closed(scalp, price, "disaster stop")
        return False

    def _bank(self, scalp: Scalp, shares: int, price: float) -> None:
        """Book ``shares`` sold at ``price``."""
        realized = (price - scalp.entry_price) * shares
        scalp.realized += realized
        scalp.shares -= shares
        self.daily_pnl += realized

    def _closed(self, scalp: Scalp, exit_price: float, reason: str) -> None:
        self.cooldowns[scalp.symbol] = now_ny()
        self.active.pop(scalp.symbol, None)
        log(
            f"[{scalp.symbol}] scalp closed @ {exit_price:.2f} realized={scalp.realized:+.2f} "
            f"({reason}) | dailyPnL={self.daily_pnl:+.2f} trades={self.trades_today}"
        )

    async def _manage(self, symbol: str, read: BookRead | None) -> None:
        scalp = self.active.get(symbol)
        if scalp is None:
            return
        if read is None:
            # Blind on depth: fall back to the quote so risk checks still run.
            quote = await self.backend.quote(symbol)
            bid = quote.get("bid") if quote else None
            if bid is None:
                return
            imb_mean = None
        else:
            bid = read.bid
            window = self.windows[symbol]
            imb_mean = sum(window) / len(window) if window else None

        if bid >= scalp.entry_price * (1 + TARGET_PCT):
            await self._exit(scalp, bid, "target")
        elif bid <= scalp.entry_price * (1 - STOP_PCT):
            await self._exit(scalp, bid, "stop")
        elif imb_mean is not None and imb_mean <= EXIT_IMBALANCE:
            await self._exit(scalp, bid, f"imbalance-flip ({imb_mean:+.2f})")
        elif (now_ny() - scalp.entry_time).total_seconds() >= MAX_HOLD_SECONDS:
            await self._exit(scalp, bid, "time-stop")

    # --- gating / bookkeeping ---

    def _entry_window(self) -> bool:
        now = now_ny()
        return ENTRY_START <= now.time() < close_shifted(ENTRY_END, now)

    def _in_cooldown(self, symbol: str) -> bool:
        since = self.cooldowns.get(symbol)
        return since is not None and now_ny() < since + timedelta(seconds=COOLDOWN_SECONDS)

    def _reset_day_if_needed(self) -> None:
        today = now_ny().date()
        if self._day != today:
            self._day = today
            self.daily_pnl = 0.0
            self.trades_today = 0
            log("new session: daily P&L and trade count reset")

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """A scalper should never inherit inventory: any leftover long in our
        universe is exited at a marketable limit right away, its disaster stop
        still working at the broker cancelled first (``_exit``)."""
        positions = await self.backend.owned_positions_answered()
        orders = (await self.backend.open_orders_answered()) if positions else []
        for symbol in SYMBOLS:
            held = int(positions.get(symbol, {}).get("position") or 0)
            if held > 0:
                log(f"[{symbol}] leftover {held} shares from a previous run; exiting")
                stop = await self.backend.adopt_exit_order(symbol, orders)
                scalp = Scalp(
                    symbol=symbol,
                    shares=held,
                    entry_price=float(positions[symbol].get("avgCost") or 0) or 1.0,
                    entry_time=now_ny(),
                    hard_stop_id=stop.get("orderId") if stop else None,
                )
                self.active[symbol] = scalp
                await self._exit(scalp, None, "reconcile-flatten")

    # --- main loop ---

    async def _cycle(self) -> None:
        self._reset_day_if_needed()
        if not is_rth(now_ny()):
            await asyncio.sleep(10)  # no reason to spin the poll loop overnight
            return
        if now_ny().time() >= close_shifted(FLATTEN_AT, now_ny()):
            for scalp in list(self.active.values()):
                await self._exit(scalp, None, "eod-flatten")
            return

        for symbol in SYMBOLS:
            read = await self._read_book(symbol)
            if read is not None:
                self.windows[symbol].append(read.imbalance)

            await self._manage(symbol, read)

            if (
                read is None
                or symbol in self.active
                or not self._entry_window()
                or self._in_cooldown(symbol)
                or self.daily_pnl <= DAILY_LOSS_LIMIT
                or self.trades_today >= MAX_TRADES_PER_DAY
                or not self._signal_long(symbol, read)
            ):
                continue
            try:
                await self._try_enter(symbol, read)
            except Exception as e:
                log(f"[{symbol}] entry error: {e}")

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        """A flatten that couldn't close: each long scalp still held gets its disaster stop back
        (as entered), or keeps the one still working."""
        out: dict[str, str | None] = {}
        for symbol, shares in held.items():
            scalp = self.active.get(symbol)
            if scalp is None or shares <= 0:
                out[symbol] = None
                continue
            level = round(scalp.entry_price * (1 - DISASTER_STOP_PCT), 2)
            out[symbol] = await self.backend.protect(symbol, int(shares), level, "SELL")
        return out

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        for scalp in list(self.active.values()):
            await self._exit(scalp, None, "flatten")

    async def _load_day(self) -> None:
        """Today's realized P&L (before fees) and scalp count from the fills, so a restart doesn't
        reset the daily loss limit or the trade cap; on a failed read both start from 0, as before."""
        execs = await self.backend.executions()
        self._day = now_ny().date()
        if execs is None:
            log("today's fills unreadable: daily P&L and trade count start at 0")
            return
        self.daily_pnl, self.trades_today = day_from_fills(execs, now_ny())
        log(f"today from fills: P&L {self.daily_pnl:+.2f} before fees, {self.trades_today} scalps")

    async def run(self) -> None:
        await self._load_day()
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | symbols={','.join(SYMBOLS)} "
            f"notional=${TARGET_NOTIONAL:.0f} enter@imb>={ENTER_IMBALANCE} "
            f"target=+{TARGET_PCT * 100:.2f}% stop=-{STOP_PCT * 100:.2f}% "
            f"hold<={MAX_HOLD_SECONDS}s trades/day<={MAX_TRADES_PER_DAY}"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(POLL_SECONDS)


# ---------------------------------------------------------------------------------------------
# OFI_RULE=turn: with a large day that turns against yesterday's direction


@dataclass
class Before:
    """What is known of a symbol before the open."""

    close: float  # yesterday's
    day_range: float  # mean true range of the last RANGE_DAYS sessions over the close before each
    ret: float  # yesterday's return


@dataclass
class Ride:
    symbol: str
    side: int  # +1 long, -1 short
    shares: int
    entry_price: float
    stop_price: float
    entry_time: datetime
    last_price: float = 0.0
    stop_id: int | None = None
    closing: str = ""  # why it is being closed, until it is flat
    stopped: bool = False  # its stop filled completely: nothing left to close or protect
    unfilled: int = 0  # exits that didn't fill completely
    odd: int = 0  # checks in a row that found its shares and its stops not matching


def _when(bar: dict) -> datetime:
    return datetime.fromisoformat(str(bar["date"]))


def days_before(rows: list[dict], today: date) -> Before | None:
    """From daily RTH bars; None with too few of them, or without yesterday's session."""
    days = [b for b in rows if str(b["date"])[:10] < today.isoformat() and b.get("close")]
    last = today - timedelta(days=1)
    while not is_trading_day(last):
        last -= timedelta(days=1)
    if len(days) <= RANGE_DAYS or str(days[-1]["date"])[:10] != last.isoformat():
        return None
    ranges = [
        (max(b["high"], a["close"]) - min(b["low"], a["close"])) / a["close"]
        for a, b in zip(days[-RANGE_DAYS - 1 :], days[-RANGE_DAYS:], strict=False)
    ]
    return Before(
        close=days[-1]["close"],
        day_range=sum(ranges) / len(ranges),
        ret=days[-1]["close"] / days[-2]["close"] - 1,
    )


def prices_at(rows: list[dict], at: datetime) -> tuple[float, float] | None:
    """(close of the minute that ended at ``at``, close DIP_MINUTES before that) from today's 1-minute bars. IB
    sends a bar for a minute without a trade too (the price before): one missing is late, so None."""
    closes = {_when(b): b.get("close") for b in rows}
    now = closes.get(at - timedelta(minutes=1))
    then = closes.get(at - timedelta(minutes=1 + DIP_MINUTES))
    return (now, then) if now and then else None


def turn_side(price: float, earlier: float, before: Before) -> int:
    """+1 / -1: go with today's direction, 0: nothing to do. Today's move from yesterday's close is large,
    yesterday didn't go that way much, and the last minutes went against it."""
    move = price / before.close - 1
    side = 1 if move > 0 else -1
    far = side * move > FAR * before.day_range
    turned = side * before.ret < YESTERDAY * before.day_range
    dip = side * (price / earlier - 1) < -DIP * before.day_range
    return side if far and turned and dip else 0


class TurnDayAlgo:
    """OFI_RULE=turn. At most one trade a symbol and day: the day's own fills say so, also after a restart."""

    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="order_flow_imbalance")
        self.active: dict[str, Ride] = {}
        self.looked: dict[str, datetime] = {}  # the last look done, by symbol
        self.known: dict[str, tuple[date, Before]] = {}
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- signal ---

    def _due_look(self) -> datetime | None:
        """The look the clock is at, for LOOK_WINDOW_SECONDS after it."""
        now = now_ny()
        at = now.replace(minute=now.minute // LOOK_MINUTES * LOOK_MINUTES, second=0, microsecond=0)
        since = (now - at).total_seconds()
        if not LOOK_DELAY_SECONDS <= since <= LOOK_WINDOW_SECONDS:
            return None
        return at if FIRST_LOOK <= at.time() <= close_shifted(LAST_LOOK, now) else None

    async def _before(self, symbol: str) -> Before | None:
        today = now_ny().date()
        known = self.known.get(symbol)
        if known is None or known[0] != today:
            rows = await self.backend.history(symbol, "1 day", "2 M", use_rth=True)
            before = days_before(rows, today)
            if before is None:
                return None
            log(
                f"[{symbol}] yesterday {before.close:.2f} ({before.ret:+.2%}), "
                f"mean daily range {before.day_range:.2%}"
            )
            known = self.known[symbol] = (today, before)
        return known[1]

    async def _look(self, symbol: str, at: datetime) -> None:
        """One look: enter if the rule says so. What can't be read is asked again until the window ends."""
        before = await self._before(symbol)
        if before is None:
            return
        rows = await self.backend.history(symbol, "1 min", "1 D", use_rth=True)
        prices = prices_at(rows, at)
        if prices is None:
            return
        side = turn_side(*prices, before)
        if side:
            execs = await self.backend.executions()
            if execs is None:
                return  # unknown isn't "not traded yet"
            if symbol in fills.traded_today(execs, ORDER_REF, now_ny()):
                self.looked[symbol] = at
                return
        self.looked[symbol] = at
        if side:
            await self._enter(symbol, side, prices[0], before)

    # --- entry ---

    @order_work
    async def _enter(self, symbol: str, side: int, price: float, before: Before) -> None:
        if not await self.backend.market_data_live():
            log(f"[{symbol}] entry skipped: market data not live")
            return
        quote = await self.backend.quote(symbol) or {}
        bid, ask, spread = quote.get("bid"), quote.get("ask"), quote.get("spread_pct")
        if not bid or not ask:
            log(f"[{symbol}] entry skipped: no live bid/ask")
            return
        if spread is not None and spread > TURN_MAX_SPREAD_PCT:
            log(f"[{symbol}] entry skipped: spread {spread:.2%} > {TURN_MAX_SPREAD_PCT:.2%}")
            return
        stop = round(before.close, 2)
        if side * ((bid if side > 0 else ask) - stop) <= 0:
            log(f"[{symbol}] entry skipped: already back at yesterday's close {stop:.2f}")
            return
        limit_price = round((ask if side > 0 else bid) * (1 + side * QUOTE_BUFFER_PCT), 2)
        shares = int(TARGET_NOTIONAL * await self.backend.size_today() // limit_price)
        if shares < 1:
            return
        action = "BUY" if side > 0 else "SELL"
        log(
            f"[{symbol}] {price / before.close - 1:+.2%} since yesterday's {before.close:.2f} "
            f"(range {before.day_range:.2%}, yesterday {before.ret:+.2%}), pausing: "
            f"{action} {shares} @ {limit_price:.2f} stop {stop:.2f} "
            f"(risk ${abs(limit_price - stop) * shares:,.0f} to the stop)"
        )
        # One bracket: the stop is live at the broker the instant the entry fills.
        result = await self.backend.enter_with_stop(symbol, action, shares, limit_price, stop)
        filled = result["filled"] if result else 0
        if filled <= 0:
            log(f"[{symbol}] entry did not fill")  # a later look may try again
            return
        fill_price = float(result.get("avgFillPrice") or limit_price)
        log(f"[{symbol}] filled {filled} @ {fill_price:.2f} | stop @ {stop:.2f}")
        self.active[symbol] = Ride(
            symbol, side, filled, fill_price, stop, now_ny(), fill_price, result["stopOrderId"]
        )

    # --- exits ---

    async def _place_stop(self, pos: Ride) -> int | None:
        action = "SELL" if pos.side > 0 else "BUY"
        return await self.backend.place_stop(pos.symbol, pos.shares, pos.stop_price, action)

    @order_work
    async def _release_stop(self, pos: Ride, held: int) -> bool:
        """Cancel the stop before closing; True once IB confirmed it ended unfilled. Not confirmed, or its
        fills unreadable: nothing is sent this cycle (an order beside a live stop could close twice).
        Filled in part: the ledger is capped at what is left, which gets a stop again."""
        outcome = await self.backend.cancel_confirmed(pos.stop_id, pos.symbol, pos.side * held)
        if outcome == "done":
            pos.stop_id = None
            return True
        if outcome == "unknown":
            log(f"[{pos.symbol}] stop {pos.stop_id} cancel not confirmed: retried next cycle")
            return False
        stop = await self.backend.order(pos.stop_id)
        if stop is None:
            log(f"[{pos.symbol}] stop {pos.stop_id} filled; its fills unreadable: retried")
            return False
        closed = min(pos.shares, int(float(stop.get("filled") or 0)))
        pos.stop_id = None
        self.backend.cap_owned(pos.symbol, pos.shares - closed)
        if closed == pos.shares:
            pos.stopped = True
            log(f"[{pos.symbol}] stop filled before its cancel: exit booked from its fills")
            return False
        price = float(stop.get("avgFillPrice") or 0.0) or pos.stop_price
        log(
            f"[{pos.symbol}] stop closed {closed} before its cancel @ {price:.2f} "
            f"realized={pos.side * (price - pos.entry_price) * closed:+.2f}; the rest re-protected"
        )
        pos.shares -= closed
        pos.stop_id = await self._place_stop(pos)
        return False

    async def _held(self, pos: Ride) -> int | None:
        """This algo's shares the account still holds on the position's side; None = unreadable."""
        owned = await self.backend.owned_positions()
        if owned is None:
            return None
        return max(0, pos.side * int((owned.get(pos.symbol) or {}).get("position") or 0))

    @order_work
    async def _exit(self, pos: Ride, reason: str) -> None:
        """Cancel the stop (confirmed), then close at a limit across the touch. Not flat after it: the
        stop goes back and the next cycle tries again."""
        if pos.stopped:
            return
        pos.closing = reason
        held = await self._held(pos)
        age = (now_ny() - pos.entry_time).total_seconds()
        if held is None or (held < pos.shares and age < ENTRY_SETTLE_SECONDS):
            return  # unreadable, or the fill may not be in the positions yet: retried next cycle
        if not await self._release_stop(pos, held):
            return
        if held < pos.shares:
            # A flatten-all or a close by hand: selling them again would open a short.
            price = pos.last_price or pos.entry_price
            log(f"[{pos.symbol}] {pos.shares - held} shares were closed elsewhere")
            pos.shares = held or pos.shares
            if not held:
                self._book(pos, price, f"~@ {price:.2f} est.", "closed elsewhere")
                return
        quote = await self.backend.quote(pos.symbol) or {}
        touch = quote.get("bid" if pos.side > 0 else "ask")
        ref = touch or pos.last_price or pos.entry_price
        buffer = QUOTE_BUFFER_PCT if touch else BLIND_BUFFER_PCT
        buffer = min(MOST_BUFFER_PCT, buffer * 4 ** min(pos.unfilled, 5))
        limit_price = round(ref * (1 - pos.side * buffer), 2)
        action = "SELL" if pos.side > 0 else "BUY"
        result = await self.backend.fill_limit(pos.symbol, action, pos.shares, limit_price)
        filled = int(result.get("filled") or 0) if result else 0
        price = float((result or {}).get("avgFillPrice") or limit_price)
        if filled >= pos.shares:
            self._book(pos, price, f"@ {price:.2f}", reason)
            return
        log(f"[{pos.symbol}] {reason} exit filled {filled} of {pos.shares}; stop back on the rest")
        pos.shares -= filled
        pos.unfilled += 1
        pos.stop_id = await self._place_stop(pos)

    def _book(self, pos: Ride, price: float, how: str, reason: str) -> None:
        realized = pos.side * (price - pos.entry_price) * pos.shares
        log(f"[{pos.symbol}] exited {how} realized={realized:+.2f} ({reason})")
        self.active.pop(pos.symbol, None)

    async def _monitor(self, positions: dict[str, dict]) -> None:
        for symbol, pos in list(self.active.items()):
            row = positions.get(symbol) or {}
            if pos.stopped or not row.get("position"):  # its stop, or a close by hand
                age = (now_ny() - pos.entry_time).total_seconds()
                if age < ENTRY_SETTLE_SECONDS and not pos.stopped:
                    continue
                filled = fills.exit_fill(
                    await self.backend.executions() or [],
                    symbol,
                    ORDER_REF,
                    "SLD" if pos.side > 0 else "BOT",
                    pos.shares,
                    pos.entry_time,
                )
                price = filled or pos.last_price or pos.entry_price
                how = f"@ {price:.2f} (fills)" if filled else f"~@ {price:.2f} est."
                self._book(pos, price, how, "stop")
                await self.backend.cancel(pos.stop_id)
                continue
            price = float(row.get("marketPrice") or 0.0)
            pos.last_price = price or pos.last_price
            if pos.closing:
                await self._exit(pos, pos.closing)
            elif await self.backend.stop_failed(symbol, pos.side, pos.stop_price, price):
                await self._exit(pos, "stop-failed")
            else:
                await self._check_stop(pos)

    @order_work
    async def _check_stop(self, pos: Ride) -> None:
        """The shares really held against the stops really working: exactly one, for all of them. Not so
        twice in a row (once can be a fill or an order on its way): its stops are cancelled, and once none is
        listed any more one is placed for what is held then. Covers a stop somebody cancelled, shares sold by
        hand and a stop of the wrong size after a restart."""
        held, listed = await self._held(pos), await self.backend.open_orders()
        if held is None or listed is None:
            return
        action = "SELL" if pos.side > 0 else "BUY"
        stops = [
            o
            for o in listed
            if (o.get("symbol"), o.get("action"), o.get("orderRef"))
            == (pos.symbol, action, ORDER_REF)
            and str(o.get("orderType", "")).startswith("STP")
            and o.get("status") not in DEAD_ORDER_STATES
        ]
        left = [int(o.get("remaining") or o.get("quantity") or 0) for o in stops]
        if held == pos.shares and left == [held]:
            pos.odd, pos.stop_id = 0, stops[0]["orderId"]
            return
        pos.odd += 1
        if pos.odd < 2:
            return
        log(f"[{pos.symbol}] holds {held} of {pos.shares} shares, stops working for {left}")
        for o in stops:
            if o.get("status") != "PendingCancel":
                await self.backend.cancel(o["orderId"])
        if stops:
            return
        if not held:
            pos.stopped = True  # booked at the next cycle
            return
        # Not listed any more because it filled? Somebody else's shares in the account can hide that.
        if pos.stop_id is not None and not await self._release_stop(pos, held):
            return
        pos.shares = held
        pos.stop_id = await self._place_stop(pos)

    # --- start, stop, main loop ---

    async def _reconcile(self) -> None:
        """Adopt the algo's own positions, each with exactly one stop: the one already working, else a new
        one at yesterday's close, or LOST_STOP_PCT from the price when that is on the wrong side or unknown."""
        positions = await self.backend.owned_positions_answered()
        orders = await self.backend.open_orders_answered()
        for o in orders:  # a stop left working for shares that were sold while the algo was off
            if o.get("orderRef") == ORDER_REF and o.get("symbol") in set(SYMBOLS) - set(positions):
                log(f"[{o['symbol']}] cancelled order {o.get('orderId')}: nothing held for it")
                await self.backend.cancel(o.get("orderId"))
        execs = (await self.backend.executions()) if positions else None
        for symbol, row in positions.items():
            held = int(row.get("position") or 0)
            entry = float(row.get("avgCost") or row.get("marketPrice") or 0.0)
            if symbol not in SYMBOLS or not held or entry <= 0:
                continue
            side = 1 if held > 0 else -1
            price = float(row.get("marketPrice") or entry)
            level = round(price * (1 - side * LOST_STOP_PCT), 2)
            pos = Ride(symbol, side, abs(held), entry, level, now_ny(), price)
            action = "SELL" if side > 0 else "BUY"
            kept = await self.backend.adopt_exit_order(symbol, orders, action)
            if kept is not None:
                pos.stop_id = kept.get("orderId")
                pos.stop_price = float(kept.get("auxPrice") or 0.0) or level
            else:
                before = await self._before(symbol)
                if before and side * (price - before.close) > 0:
                    pos.stop_price = round(before.close, 2)
                pos.stop_id = await self._place_stop(pos)
            if execs is not None and symbol not in fills.traded_today(execs, ORDER_REF, now_ny()):
                pos.closing = LEFTOVER
            self.active[symbol] = pos
            log(
                f"[{symbol}] adopted {held} @ {entry:.2f}; "
                f"{'existing ' if kept else ''}stop @ {pos.stop_price:.2f}"
            )

    async def _cycle(self) -> None:
        now = now_ny()
        if not is_rth(now):
            return
        for pos in self.active.values():  # of an earlier day: out at the first chance
            if pos.entry_time.date() != now.date():
                pos.closing = pos.closing or LEFTOVER
        if now.time() >= close_shifted(LEAVE_AT, now):
            for pos in list(self.active.values()):
                pos.closing = pos.closing or "close"
        at = self._due_look()
        due = [s for s in SYMBOLS if at and s not in self.active and self.looked.get(s) != at]
        positions = await self.backend.positions_or_none() if self.active or due else {}
        if positions is None:
            return  # unknown isn't flat: try again next cycle
        await self._monitor(positions)
        for symbol in due:
            if (positions.get(symbol) or {}).get("position"):
                continue  # never beside somebody's shares
            try:
                await self._look(symbol, at)
            except Exception as e:
                log(f"[{symbol}] look error: {e}")

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        for pos in list(self.active.values()):
            await self._exit(pos, "flatten")

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        """A flatten that couldn't close: each position still held gets its stop back, or keeps
        the one still working."""
        out: dict[str, str | None] = {}
        for symbol, shares in held.items():
            pos = self.active.get(symbol)
            if pos is None or not shares:
                out[symbol] = None
                continue
            action = "SELL" if pos.side > 0 else "BUY"
            out[symbol] = await self.backend.protect(
                symbol, int(abs(shares)), pos.stop_price, action
            )
        return out

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | rule=turn symbols={','.join(SYMBOLS)} "
            f"notional=${TARGET_NOTIONAL:.0f} looks every {LOOK_MINUTES}m "
            f"{FIRST_LOOK:%H:%M}-{LAST_LOOK:%H:%M}, stop at yesterday's close, out {LEAVE_AT:%H:%M}"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def make_algo() -> TurnDayAlgo | OrderFlowImbalanceAlgo:
    """The rule that runs (OFI_RULE); the backtester asks here too."""
    return TurnDayAlgo() if RULE == "turn" else OrderFlowImbalanceAlgo()


def main() -> None:
    run_algo(make_algo(), log)


if __name__ == "__main__":
    main()
