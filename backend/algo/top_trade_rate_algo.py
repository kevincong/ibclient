"""Top Trade Rate algo.

Entries depend on one thing: the order book. The TOP_TRADE_RATE scanner names
the active stocks; IB allows only a few Level 2 lines at once, so DEPTH_LINES
of them are watched at a time: the best ranked (rank_score), in turns. Each is polled every second
for its depth-weighted book imbalance (utils.indicators.book_imbalance):

    imbalance = (B - A) / (B + A), level i weighted LEVEL_DECAY ** i

When the mean over the last IMBALANCE_WINDOW polls reaches ENTER_IMBALANCE and
the latest poll still agrees (ENTER_LAST_MIN), the algo buys right away on bid
pressure. Ask pressure does nothing unless TTR_SHORTS=1 (then: short, RTH only).
There is no trend, momentum, relative-volume, tape or index filter: the entry doesn't wait for a
move that has already happened.

What remains around the signal is risk control, not signal: listed stock/ADR/
ETF at $2 or more, spread gate, cooldowns, daily loss limit (live accounts
only), fee check and session windows. There is no cap on open positions.

Risk design, from the "stocks in play" research (Zarattini, Barbon & Aziz, SSRN
4729284): stops are multiples of each symbol's own short-term volatility, and
shares = dollar risk / stop distance, capped by a notional ceiling.

Longs and shorts (TTR_SHORTS=1, or held from an earlier run) run the same exits, mirrored; "+0.5x stop" below means in the
position's favor, "high" its best price, "sell" its closing side.

Exits are broker-managed by default (TTR_NATIVE_EXITS=0 falls back to the
software ladder): the entry bracket's stop is an IB *adjustable stop* that
IB itself converts, at +0.5x stop, into a trailing stop starting at the entry
price and trailing 1x stop width behind the high. No polling delay and no
cancel/replace window. The software still widens the trail in tiers as a
runner goes further and runs the end-of-day exit. With TTR_FLIP_EXIT=1 it
also closes a position in profit at once when its book turns against it (the
flip exit, off by default). There is no time stop.

Scale-out (SCALE_OUT_FRACTION, off by default: the whole position rides the
trail): after the fill a take-profit limit for that fraction of the shares at
the same +0.5x joins the stop's OCA group (reduce-on-fill, type 2), so its
fill shrinks the stop to the runner. (It can't be a bracket child: TWS
resizes attached orders to the parent's quantity.) If TWS reports no OCA
group, no take-profit is placed.

Software ladder (per position, all widths = f(stop width)):
  +0.5x stop  ->  ratchet the stop to breakeven — the trade can no longer
                  lose (with the scale-out on: first SELL that fraction at
                  the bid, banking the mini profit)
  +1.0x stop  ->  graduate the runner to a trailing stop, widened in tiers as
                  it runs

Every closed trade is journaled to logs/top_trade_rate_journal.csv with its
entry features, real fills and commissions (from /orders/executions), the
result in R, and its max favorable/adverse excursion, so thresholds can be
tuned from data instead of guessed. Open trades are saved to
logs/top_trade_rate.open.json, so a trade closed while the algo is stopped is
still journaled (from its fills) on the next start.

Sessions (TTR_SESSIONS, default RTH): any of RTH, EXT (pre-market and
after-hours) and OVERNIGHT. Positions may carry across adjacent enabled
sessions and are flattened FLATTEN_BEFORE_CLOSE_MINUTES before the enabled
block ends (e.g. RTH only: before the real close, 12:55 on a 13:00
early-close day). Outside RTH IB stops are unreliable and overnight is
limit-only, so there:
  * entries are session-routed marketable limits (overnight -> OVERNIGHT
    venue, which needs IB overnight permission), sized at EXT_RISK_FACTOR of
    the normal risk, behind a tighter spread gate;
  * protection is software-managed off the live bid every MONITOR_INTERVAL:
    stop, then from +0.5x stop a trail from the entry 1x stop behind the
    high — the same shape as the broker-managed RTH exits;
  * crossing into/out of RTH swaps broker-held and software-held protection.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP, so it never
competes with the backend/UI for the market-data session.

Run (backend must be up):
    python backend/algo/top_trade_rate_algo.py
"""

import asyncio
import json
import math
import os
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from utils import (
    BACKEND_URL,
    BackendClient,
    algo_key,
    algo_ref,
    book_imbalance,
    breakeven_stop,
    clock,
    fills,
    half_spread,
    make_logger,
    now_ny,
    order_flags,
    order_work,
    run_algo,
    run_logger,
    session_end,
)
from utils import session as market_session
from utils.day_state import DayState
from utils.pullback import PullbackAlgo

# Cadence
POLL_INTERVAL_SECONDS = 60  # scanner refresh (and the depth turn when ranking is off)
# Depth goes to the best-ranked scanner names (see the ranking section below): at
# every scan the lines go to that minute's best-ranked eligible names, so a watch
# lasts while its name stays at the top and ends when it doesn't (the scanner's
# tail changes every minute). RANK_TOP names are logged per scan. Quotes of the
# scanner names are sampled every RANK_QUOTE_SECONDS for the ranking's spread and
# mid momentum.
RANK_DEPTH = os.environ.get("TTR_RANK", "1") != "0"
NY = ZoneInfo("America/New_York")
RANK_TOP = int(os.environ.get("TTR_RANK_TOP", "6"))
RANK_QUOTE_SECONDS = 10
RANK_QUOTE_MAX = 25  # scanner names whose quotes are sampled
RANK_HISTORY_CONCURRENCY = 4  # bar requests in flight while ranking
MONITOR_INTERVAL_SECONDS = 5  # P&L / exit monitor
ENTRY_SETTLE_SECONDS = 15  # grace after a fill before the monitor may treat a position as
# "gone" — the backend's /positions/ can lag a just-filled order

# Entry signal: depth-weighted book imbalance, see the module docstring.
DEPTH_LINES = int(os.environ.get("TTR_DEPTH_LINES", "3"))  # IB allows 3 concurrent depth requests
DEPTH_POLL_SECONDS = 1.0
DEPTH_ROWS = 10  # rows per side; SMART depth repeats a price per exchange
DEPTH_LEVELS = 5  # distinct prices per side that count
LEVEL_DECAY = 0.6  # weight of level i is LEVEL_DECAY ** i: the touch dominates
IMBALANCE_WINDOW = 5  # polls (~5 s): a lean that lasts, not one flickering quote
ENTER_IMBALANCE = float(os.environ.get("TTR_ENTER_IMBALANCE", "0.6"))
ENTER_LAST_MIN = float(os.environ.get("TTR_ENTER_LAST_MIN", "0.45"))
# Flip exit (off by default; TTR_FLIP_EXIT=1 turns it on): it roughly doubled
# the simulated loss at every book edge from 0 to 0.2, in both halves of the
# 20 days tested: it turns a few large trail wins into many $2 ones, each
# paying two more commissions.
# When on: keep reading the book of positions that are in profit, and close
# one at once when its book leans against it while the close would still net
# a gain after fees. The lean must be strong (a 3-read mean of 0.5, the
# latest 0.35), so noise doesn't close a winner, but only 3 reads (~3 s)
# long, so a real turn closes it quickly. Up to FLIP_LINES of the depth lines
# go to held positions (those in profit first, least recently read first);
# the rest scan for entries.
FLIP_EXIT = os.environ.get("TTR_FLIP_EXIT", "0") != "0"
# Short time stop (seconds, default 600; TTR_SHORT_TIME_STOP=0 turns it off): a
# short that hasn't reached the break-even arm (+BREAKEVEN_FRACTION x stop) by
# then is closed. The book lean has no measurable direction past ~10 min for
# either side, and shorts held against the universe's up-drift ran into their
# stops (paper 11-24/25: 1 win in 28; 5-s replay of the rule +$171 on 27 shorts,
# every day positive; longs worse with it). Pre-registered ST10 passed its forward
# judge (paper 12-02..12-08): +$165.91 over 120 shorts vs no short time stop, 4 of 5
# days better.
SHORT_TIME_STOP = int(os.environ.get("TTR_SHORT_TIME_STOP", "600"))
FLIP_LINES = int(os.environ.get("TTR_FLIP_LINES", "2"))
FLIP_MIN_PROFIT = float(os.environ.get("TTR_FLIP_MIN_PROFIT", "0"))  # $ net of fees
FLIP_IMBALANCE = float(os.environ.get("TTR_FLIP_IMBALANCE", "0.5"))
FLIP_LAST_MIN = float(os.environ.get("TTR_FLIP_LAST_MIN", "0.35"))
FLIP_WINDOW = 3  # reads (~3 s)
FLIP_FRESH_SECONDS = 90  # a new position is guarded at once, whatever its P&L
# Save every book read, in the book recorder's format but in a folder of its own,
# backtest/data/book_ttr/: these are names the algo chose, and mixing them in
# would bias the recorder's sample (and count a second twice).
RECORD_BOOKS = os.environ.get("TTR_RECORD_BOOKS", "0") == "1"
DEPTH_FAIL_LOG_AFTER = 10  # consecutive empty reads before saying so (rotation causes a few)

# Entry guards
# Price floor. Below about $2 a cent is 50+ bps, so the 0.8% minimum stop is
# only a cent or two away from the entry.
MIN_PRICE = float(os.environ.get("TTR_MIN_PRICE", "2"))
# Never traded (comma-separated): names other algos trade in the same account,
# where IB would net the two positions.
EXCLUDE = {s.strip().upper() for s in os.environ.get("TTR_EXCLUDE", "").split(",") if s.strip()}
# The lean must be new: an entry needs the 5-read mean to have been inside
# +/- this (no lean) at some point while the symbol was watched, before it
# crossed the entry threshold. A book already leaning when its turn starts
# is a standing state, not a signal. 0: off.
FRESH_LEAN_BELOW = float(os.environ.get("TTR_FRESH_LEAN_BELOW", "0.25"))
# Contract types allowed (IB ContractDetails.stockType). ETFs, leveraged and
# inverse ones included, trade like any stock: the algo goes both ways, so an
# inverse ETF is just another book. Unknown type (lookup failed) is allowed
# rather than blocking.
ALLOWED_STOCK_TYPES = {"COMMON", "ADR", "REIT", "ETF"}
# Exclude OTC / pink sheets: thin books gap through stops.
EXCLUDED_EXCHANGES = {"PINK", "OTC", "OTCBB", "GREY"}
MIN_SHARES = 1  # 1 share is fine; this only guards against 0 (price > notional)
LIMIT_SLIPPAGE_PCT = 0.005  # fallback limit buffer when no live bid/ask
QUOTE_BUFFER_PCT = 0.001  # buffer past the touch when pricing off the live quote
MAX_SPREAD_PCT = 0.004  # skip entries when spread/mid > 0.4%: the round-trip
# cost there eats most of the profit trigger
UNFILLED_COOLDOWN_MINUTES = 15
SPREAD_COOLDOWN_MINUTES = 5
NO_BARS_COOLDOWN_MINUTES = 5

# Volatility for the stop width (1-min bars, ~30 min)
VOL_DURATION = "3600 S"  # 1h request (IBKR-friendly); sliced below
VOL_BAR_SIZE = "1 min"
VOL_WINDOW_BARS = 30
VOL_MIN_BARS = 22

# Risk — volatility-scaled brackets (Zarattini/Barbon/Aziz size stops off ATR /
# N-sigma noise, never fixed percentages). Each position's stop width is a
# multiple of the symbol's realized 30-min volatility at entry, clamped sane;
# every other bracket (mini-profit, trail trigger, tiers) is a fraction of it.
STOP_VOL_MULT = 1.5  # stop width = 1.5 x realized 30-min vol
MIN_STOP_PCT = 0.008  # clamp: never tighter than 0.8% (spread noise)
MAX_STOP_PCT = 0.025  # clamp: never wider than 2.5% (risk ceiling)
HARD_STOP_PCT = 0.015  # fallback width for adopted/unknown-vol positions
BREAKEVEN_FRACTION = 0.5  # mini-profit trigger = 0.5 x stop width: bank half,
# ratchet the rest to breakeven (trade can't lose)
# Fraction of the position sold at the mini-profit. 0 = none: the whole
# position rides the trail. Backtests (20 days, 88 names, $12 and $50 risk)
# lost less without the scale-out: it halves the winners and adds an order fee
# that is a third of its own gain at this size. Worth revisiting (0.5) only
# with a much larger RISK_PER_TRADE.
SCALE_OUT_FRACTION = 0.0
TRAIL_TRIGGER_FRACTION = 1.0  # graduate the runner to a trail at 1.0 x stop width
# Shorts arm break-even at the all-cost line itself (TTR_SHORT_BE_AT_COST, default on; "0" = the
# +BREAKEVEN_FRACTION x stop arm of longs): IB turns a short's stop into the trail from
# break-even after all costs as soon as price is a tick past that line. Pre-registered XS1,
# judged once on the ttr shorts of 12-02..12-08 replayed on 5-s bars: +0.159 R per short vs
# the +0.5 R arm (t 3.38, n 120; +0.151 R without the largest; tune days 11-24..12-01 +0.190 R).
SHORT_BE_AT_COST = os.environ.get("TTR_SHORT_BE_AT_COST", "1") != "0"
# Short entries (TTR_SHORTS=1 turns them on; off since 2026-12-28): a sell signal does nothing.
# Real trades 11-24..12-24 at Tiered: 386 shorts lost $1.79 each (t -3.8 over 22 days; they lost
# before fees too), 387 longs $0.67 (t -1.3; +$0.15 before fees). Same order in both parts of the
# month. A short still held from an earlier run is managed to its exit as before.
SHORTS = os.environ.get("TTR_SHORTS", "0") == "1"
# No short entry on a name under SEC Rule 201 (TTR_SKIP_SSR_SHORTS, default on; "0" = off): there a
# short can't take the bid, so it rests above it and fills when buyers lift it. Unknown state (None)
# counts as restricted. Real ttr shorts at Tiered: those entered under the restriction netted less
# than the rest on the tune days 11-25..12-04 (21 shorts, $-6.22 a trade vs $-2.27) and summed $-9.57
# over 14 on the judge days 12-07..12-11 ($-0.68 vs $-0.64): skipping them nets more on both.
SKIP_SSR_SHORTS = os.environ.get("TTR_SKIP_SSR_SHORTS", "1") != "0"
# Dynamic trail tiers, in stop-width multiples: the further the runner goes,
# the wider the (widen-only) trail. Thresholds/widths scale with the position's
# stop width so quiet and wild symbols get equivalent treatment.
TRAIL_TIERS = [
    (1.0, 1.00),  # up to +2.0x stop: trail 1.00x stop width (0.66x was shaken
    (2.0, 1.00),  # out at breakeven too often in backtests)
    (3.3, 1.33),  # +3.3x stop: trail 1.33x
    (5.3, 2.00),  # +5.3x stop: trail 2.00x
    (8.0, 2.66),  # +8.0x stop: trail 2.66x
]
# Broker-managed exits (bracket take-profit + IB adjustable stop); "0" uses
# the software ladder (_bank_mini_profit / _graduate_to_trailing) instead.
NATIVE_EXITS = os.environ.get("TTR_NATIVE_EXITS", "1") != "0"
# Exit ladder X5 (RTH, broker stops; on by default, TTR_EXIT_LADDER=0 = the exits before it).
# Judged 2026-12-03 on ttr's real trades (5-second replays, 11-27..12-03, 92 trades): +0.068 R
# a trade vs the exits it replaced (paired t 1.32), giving back 15% of the peak profit vs 37%.
# Every step only tightens the stop:
# - break-even: the stop moves to the all-cost break-even line once the price is LADDER_BE_R past it
#   (IB's adjustable stop does it at the trigger: a plain stop move, no trail);
# - lock: at +LADDER_LOCK_AT_R past entry the stop locks +LADDER_LOCK_R;
# - trail: from +LADDER_TRAIL_AT_R a trail LADDER_FIRST_W x the tier width (0.5 R) behind; the
#   TRAIL_TIERS widths from the 3.3 R tier on.
EXIT_LADDER = os.environ.get("TTR_EXIT_LADDER", "1") != "0"
LADDER_BE_R = 0.05
LADDER_LOCK_AT_R, LADDER_LOCK_R = 0.5, 0.25
LADDER_TRAIL_AT_R = 1.5
LADDER_FIRST_W = 0.5
TRAIL_MIN_PCT = 0.5  # absolute clamp on placed trail width (percent)
TRAIL_MAX_PCT = 4.0

# Sizing — risk-based (the paper's 1%-of-capital rule, expressed in dollars):
# shares = RISK_PER_TRADE / stop distance, capped by MAX_NOTIONAL. Equal risk
# per trade instead of equal notional.
RISK_PER_TRADE = float(
    os.environ.get("TTR_RISK_PER_TRADE", "12")
)  # $ lost if the initial stop is hit
MAX_NOTIONAL = float(
    os.environ.get("TTR_MAX_NOTIONAL", "1500")
)  # hard notional cap regardless of stop tightness

# Halt new entries once today's realized P&L is below this. Live accounts
# only: on a paper account (the backend's /health mode) there is no limit.
DAILY_LOSS_LIMIT = float(os.environ.get("TTR_DAILY_LOSS_LIMIT", "-30"))
# Costs: IB charges per order, so a small position can't earn its fees back.
FEE_PER_ORDER = float(os.environ.get("TTR_FEE_PER_ORDER", "1.0"))
# Skip an entry whose round-trip fees (2 orders) exceed this share of its risk.
MAX_FEE_RISK = float(os.environ.get("TTR_MAX_FEE_RISK", "0.4"))
COOLDOWN_MINUTES = 10  # after a losing exit (stop-out: regime likely turned)
WINNER_COOLDOWN_MINUTES = 5  # after a profitable exit — trends that paid once
# often continue; allow earlier re-entry
# Minutes before the enabled block of sessions ends (the real close for RTH
# only; see the module docstring): no new entries, then flatten.
NO_ENTRY_BEFORE_CLOSE_MINUTES = 15
FLATTEN_BEFORE_CLOSE_MINUTES = 5
# No new entries this close to any session change: the fill would land as the
# exits hand over between broker and software (RTH <-> EXT), or in a new book.
NO_ENTRY_BEFORE_SESSION_CHANGE_MINUTES = 5

# Sessions this run trades: TTR_SESSIONS=RTH,EXT,OVERNIGHT (any subset).
ALL_SESSIONS = ("RTH", "EXT", "OVERNIGHT")


def _parse_sessions(raw: str) -> frozenset[str]:
    chosen = {p.strip().upper() for p in raw.split(",") if p.strip()}
    unknown = chosen - set(ALL_SESSIONS)
    if unknown or not chosen:
        raise SystemExit(f"TTR_SESSIONS must be a subset of {','.join(ALL_SESSIONS)}, got {raw!r}")
    return frozenset(chosen)


SESSIONS = _parse_sessions(os.environ.get("TTR_SESSIONS", "RTH"))
# Outside RTH: software stops can slip on thin books, so risk less and demand
# a tighter market.
EXT_RISK_FACTOR = 0.5
MAX_SPREAD_PCT_EXT = 0.003

# Entry-signal columns in the trade journal (fixed so the CSV header is stable).
JOURNAL_FEATURES = [
    "imbalance",
    "imbalance_last",
    "vol30_pct",
    "spread_pct",
    "category",
    "session",
]

log = make_logger("top_trade_rate")

# ActivePosition fields saved for trades still open (with entry_time): what the
# journal needs if the trade closes while the algo isn't running.
OPEN_TRADE_FIELDS = (
    "symbol",
    "side",
    "shares",
    "initial_shares",
    "entry_price",
    "stop_pct",
    "last_market_price",
    "high_price",
    "low_price",
    "booked_pnl",
    "scaled_out",
    "scale_skipped",
    "trailing_placed",
    "category",
    "features",
)
EXCURSION_TIMEOUT_SECONDS = 5.0  # journal detail: never hold up exits for it
# A resting trail as IB reports it: our own TRAIL order, or "FIX PEGGED" — what an
# adjustable stop becomes once IB has converted it to a trail at its trigger.
TRAIL_ORDER_TYPES = ("TRAIL", "FIX PEGGED")
ORDER_REF = algo_ref("top_trade_rate")  # BackendClient(owner=...) tags our orders with this
# Our own close reports its fills and commissions a moment later.
FILL_WAIT_SECONDS = 3.0
FILL_POLL_SECONDS = 0.25


def _fees_note(commission: float | None) -> str:
    return f" after ${commission:.2f} fees" if commission is not None else " (approx)"


def scale_out_qty(shares: int, gain_per_share: float) -> int:
    """Shares to sell at the mini profit, or 0 when the position can't be split
    or the sale wouldn't earn back its own order fee."""
    half = int(shares * SCALE_OUT_FRACTION)
    if not 1 <= half < shares or half * gain_per_share < FEE_PER_ORDER:
        return 0
    return half


def trail_width_mult(r_multiple: float) -> float:
    """Trail width, in stop widths, for a runner ``r_multiple`` stop widths in
    profit: the widest tier whose threshold it has reached."""
    width = TRAIL_TIERS[0][1]
    for threshold, mult in TRAIL_TIERS:
        if r_multiple >= threshold:
            width = mult
    return width


def _ladder_adjust(stop: dict | None, key: str) -> float:
    """An adopted plain stop's IB adjustment (``triggerPrice`` / ``adjustedStopPrice`` of the
    open order) under the exit ladder, so a restart knows where IB moves it; 0 when none."""
    if not (EXIT_LADDER and stop and stop.get("orderType") == "STP"):
        return 0.0
    return float(stop.get(key) or 0.0)


def ladder_stop(side: int, entry: float, r: float, best: float, breakeven: float) -> float | None:
    """The stop level the exit ladder wants below the trail, for a position whose best price so
    far is ``best`` (one R = ``r`` per share; ``breakeven`` = the all-cost break-even line), or
    None while it wants the initial stop. The trail itself starts at LADDER_TRAIL_AT_R."""
    level = None
    if side * (best - breakeven) >= LADDER_BE_R * r:
        level = breakeven
    if side * (best - entry) >= LADDER_LOCK_AT_R * r:
        lock = entry + side * LADDER_LOCK_R * r
        level = lock if level is None else (max(level, lock) if side > 0 else min(level, lock))
    return None if level is None else round(level, 2)


def realized_today(execs: list[dict]) -> float:
    """Today's realized P&L (after fees) on the symbols this algo traded,
    including manual closes of them; other algos' fills don't count."""
    return fills.realized_today(execs, ORDER_REF, now_ny())


def _round(value: float | None, digits: int):
    return "" if value is None else round(value, digits)


@dataclass
class ActivePosition:
    symbol: str
    shares: int
    entry_price: float
    entry_time: datetime
    stop_pct: float = HARD_STOP_PCT  # this position's vol-scaled stop width
    last_market_price: float = 0.0
    hard_stop_id: int | None = None
    trailing_id: int | None = None
    trailing_placed: bool = False
    trail_pct: float = 0.0  # currently-placed trail width; widened as profit grows
    breakeven_moved: bool = False  # hard stop already at break-even (after all costs)
    half_spread: float = 0.0  # $ half the quoted spread at entry, for break-even
    scaled_out: bool = False  # mini profit already banked on half the position
    scale_skipped: bool = False  # too small to scale out of: rides the trail whole
    # Journal bookkeeping
    initial_shares: int = 0
    category: str | None = None
    high_price: float = 0.0  # best/worst price seen while held (MFE/MAE)
    low_price: float = 0.0
    booked_pnl: float = 0.0  # P&L already added to daily_pnl (scale-outs)
    # Broker-managed exits (see NATIVE_EXITS)
    native: bool = False
    tp_id: int | None = None  # resting half-size take-profit limit
    tp_price: float = 0.0
    tp_remaining: int = 0  # take-profit shares not yet filled
    adjust_trigger: float = (
        0.0  # price at which IB adjusts the stop (a trail; the ladder: break-even)
    )
    # the level IB moves the stop to at adjust_trigger (stop_adjust_stop_price: priced off the
    # entry's limit, the worst-case fill, so on a better fill it sits past breakeven_level())
    adjust_stop: float = 0.0
    stop_at: float = 0.0  # the exit ladder's current broker stop level (0: the initial stop)
    # Software-managed protection (outside RTH): no broker stop is working.
    soft: bool = False
    soft_stop: float = 0.0
    features: dict | None = None  # entry signal snapshot for the journal
    exit_at: datetime | None = None  # last exit fill, set when the trade is settled
    manual_exit: bool = False  # its last exit fill wasn't our order (set when settled)
    side: int = 1  # +1 long, -1 short; shares stay positive either way

    def __post_init__(self) -> None:
        self.initial_shares = self.initial_shares or self.shares
        self.high_price = self.high_price or self.entry_price
        self.low_price = self.low_price or self.entry_price

    def breakeven_level(self) -> float:
        """Where a stop-out nets >= 0 after both commissions, the exit's
        half-spread and slippage: the floor of every break-even / trail stop."""
        return breakeven_stop(self.entry_price, self.side, self.shares, self.half_spread)

    def stop_floor(self, price: float) -> float | None:
        """The best floor a trailing stop may sit at with the price at
        ``price``: break-even after all costs once the price is beyond it,
        else the entry once the price is beyond that, else none (a floor on
        the wrong side of the price would sell at once)."""
        for level in (self.breakeven_level(), self.entry_price):
            if self.side * (price - level) > 0:
                return level
        return None

    @property
    def exit_action(self) -> str:
        return "SELL" if self.side > 0 else "BUY"

    @property
    def best_price(self) -> float:
        return self.high_price if self.side > 0 else self.low_price

    @property
    def worst_price(self) -> float:
        return self.low_price if self.side > 0 else self.high_price

    def gain(self, price: float) -> float:
        """Per-share profit at ``price``, whichever side the position is on."""
        return self.side * (price - self.entry_price)

    def stop_level(self) -> float:
        """The original vol-scaled stop off the entry."""
        return round(self.entry_price * (1 - self.side * self.stop_pct), 2)


@dataclass
class Watch:
    """A symbol being watched for an imbalance, ready to enter at once: its
    size and stop are worked out before the signal, not after it."""

    symbol: str
    price: float
    shares: int
    stop_pct: float  # vol-scaled stop width used for sizing and brackets
    vol30: float
    category: str | None = None
    samples: deque = field(default_factory=lambda: deque(maxlen=IMBALANCE_WINDOW))
    failures: int = 0  # consecutive polls without a usable book
    calm: bool = False  # the book has been seen without a lean (see FRESH_LEAN_BELOW)


# --- Which scanner names get the depth lines (RANK_DEPTH) ---
#
# IB allows 3 depth books at once, and the TOP_TRADE_RATE scanner names 20 or
# more stocks. Rotating through all of them gives each a minute of depth every
# quarter of an hour. Instead every candidate is scored from data that is not
# limited the way depth is (quotes and 1-minute bars), and depth goes to the
# best few.
#
# The score is a weighted sum of parts, each in [0, 1]:
#
# * ``cost``      — a tight spread: an entry pays half of it and the exit the
#                   other half, against moves that are often only a few bps.
# * ``move``      — the typical 1-minute range against the spread: a stock has
#                   to move enough to pay its own spread.
# * ``trend``     — how fast it is moving right now, up or down (the algo
#                   trades both sides): the larger of the 5-minute move and
#                   the mid-price move over the last 60 s, each in units of
#                   the stock's own 1-minute volatility. Mid prices for the
#                   short window because trade prices bounce between bid and
#                   ask. (A signed "likely to rise" tilt was tried first: on
#                   20 days of bars nothing predicted the next minute's
#                   direction once the bounce was removed, and in backtests
#                   the tilt made results worse.)
# * ``surge``     — volume of the last 3 completed minutes against the
#                   stock's own average of the 30 before: a stock trading far
#                   more than usual for itself.
# * ``activity``  — recent dollar volume, ranked among the candidates.
# * ``scanner``   — IB's own trade-rate rank.

# Weights of the parts (they need not sum to 1; the score is relative).
RANK_WEIGHTS = {
    "cost": 0.20,
    "move": 0.15,
    "trend": 0.20,
    "surge": 0.20,
    "activity": 0.10,
    "scanner": 0.15,
}
RANK_SPREAD_CEILING_BPS = 20.0  # cost part is 0 at or beyond this spread
RANK_MOVE_FULL_RATIO = 20.0  # move part is 1 when the 1-min range is 20x the spread
RANK_RANGE_BARS = 15  # 1-minute bars the typical range is the median of
RANK_ACTIVITY_BARS = 5  # recent bars whose dollar volume counts
RANK_TREND_BARS = 5  # minutes of the trend part's bar move
RANK_TREND_SCALE = 1.5  # trend in sigmas giving tanh(1) ~ 0.76 of the way
RANK_SURGE_BARS = 3  # recent completed minutes...
RANK_SURGE_BASE_BARS = 30  # ...against the average of this many before them
RANK_SURGE_FULL = 4.0  # surge part is 1 at 4x the stock's own volume
RANK_UP_LOOKBACK_SECONDS = 60  # mid momentum window
RANK_UP_MIN_SECONDS = 20  # shorter histories don't count


@dataclass
class RankCandidate:
    """What is known about a scanner symbol right now."""

    symbol: str
    scan_rank: int  # 0 = top of the scanner
    scan_size: int
    spread_bps: float | None = None
    range_bps: float | None = None  # median 1-min high-low, bps of price
    sigma_bps: float | None = None  # sd of 1-min returns, bps
    dollar_volume: float | None = None  # over the last RANK_ACTIVITY_BARS bars
    trend_bps: float | None = None  # move over the last RANK_TREND_BARS bars, bps
    surge: float | None = None  # recent volume / the stock's own average
    mid_move_bps: float | None = None  # mid change over RANK_UP_LOOKBACK_SECONDS
    parts: dict = field(default_factory=dict)
    score: float = 0.0


def _unit(x: float) -> float:
    return min(1.0, max(0.0, x))


def rank_bar_stats(bars: list[dict]) -> dict:
    """From 1-minute bars (oldest first; the last may still be forming):
    ``range_bps`` (median high-low), ``sigma_bps`` (sd of returns),
    ``dollar_volume`` (last few bars), ``trend_bps`` (move over the last
    RANK_TREND_BARS) and ``surge`` (volume of the last completed minutes
    against the stock's own average before them). Missing ones are None."""
    out = dict.fromkeys(("range_bps", "sigma_bps", "dollar_volume", "trend_bps", "surge"))
    good = [b for b in bars if b.get("close") and b.get("high") and b.get("low")]
    if len(good) < 5:
        return out
    ranges = sorted((b["high"] - b["low"]) / b["close"] * 1e4 for b in good[-RANK_RANGE_BARS:])
    out["range_bps"] = ranges[len(ranges) // 2]
    closes = [b["close"] for b in good[-31:]]
    rets = [(closes[i] / closes[i - 1] - 1) * 1e4 for i in range(1, len(closes))]
    out["sigma_bps"] = math.sqrt(sum(r * r for r in rets) / len(rets)) if rets else None
    out["dollar_volume"] = sum(
        (b.get("volume") or 0) * b["close"] for b in good[-RANK_ACTIVITY_BARS:]
    )
    if len(good) > RANK_TREND_BARS:
        out["trend_bps"] = (good[-1]["close"] / good[-1 - RANK_TREND_BARS]["close"] - 1) * 1e4
    done = good[:-1]  # the last bar may still be forming: its volume is partial
    if len(done) >= RANK_SURGE_BARS + 10:
        recent = done[-RANK_SURGE_BARS:]
        base = done[-RANK_SURGE_BARS - RANK_SURGE_BASE_BARS : -RANK_SURGE_BARS]
        base_avg = sum(b.get("volume") or 0 for b in base) / len(base)
        if base_avg > 0:
            out["surge"] = sum(b.get("volume") or 0 for b in recent) / len(recent) / base_avg
    return out


class MidTracker:
    """Recent mid prices per symbol, from quote samples."""

    def __init__(self, keep_seconds: float = 3 * RANK_UP_LOOKBACK_SECONDS) -> None:
        self.keep = keep_seconds
        self._mids: dict[str, deque] = {}

    def add(self, symbol: str, t: float, bid: float | None, ask: float | None) -> None:
        if not bid or not ask or bid <= 0 or ask <= bid:
            return
        series = self._mids.setdefault(symbol, deque())
        series.append((t, (bid + ask) / 2))
        while series and series[0][0] < t - self.keep:
            series.popleft()

    def move_bps(self, symbol: str, now: float) -> float | None:
        """Mid change over the last RANK_UP_LOOKBACK_SECONDS (from the oldest
        sample inside it), bps; None with too short a history."""
        series = self._mids.get(symbol)
        if not series:
            return None
        start = next((s for s in series if s[0] >= now - RANK_UP_LOOKBACK_SECONDS), None)
        end = series[-1]
        if start is None or end[0] - start[0] < RANK_UP_MIN_SECONDS:
            return None
        return (end[1] / start[1] - 1) * 1e4

    def forget(self, keep: set[str]) -> None:
        for symbol in [s for s in self._mids if s not in keep]:
            del self._mids[symbol]


def rank_score(candidates: list[RankCandidate], weights: dict | None = None) -> list[RankCandidate]:
    """Fill in each candidate's parts and score; best first. A part that
    can't be computed counts as 0.5 (neither for nor against)."""
    w = weights or RANK_WEIGHTS
    volumes = sorted(c.dollar_volume for c in candidates if c.dollar_volume is not None)
    for c in candidates:
        parts = {}
        parts["cost"] = (
            _unit(1 - c.spread_bps / RANK_SPREAD_CEILING_BPS) if c.spread_bps is not None else 0.5
        )
        if c.range_bps is not None and c.spread_bps:
            ratio = max(c.range_bps / c.spread_bps, 1.0)
            parts["move"] = _unit(math.log(ratio) / math.log(RANK_MOVE_FULL_RATIO))
        else:
            parts["move"] = 0.5
        trends = []
        if c.sigma_bps:
            if c.trend_bps is not None:
                trends.append(abs(c.trend_bps) / (c.sigma_bps * math.sqrt(RANK_TREND_BARS)))
            if c.mid_move_bps is not None:
                trends.append(abs(c.mid_move_bps) / c.sigma_bps)
        parts["trend"] = math.tanh(max(trends) / RANK_TREND_SCALE) if trends else 0.5
        if c.surge is not None:
            parts["surge"] = _unit(math.log(max(c.surge, 1.0)) / math.log(RANK_SURGE_FULL))
        else:
            parts["surge"] = 0.5
        if c.dollar_volume is not None and len(volumes) > 1:
            below = sum(1 for v in volumes if v < c.dollar_volume)
            parts["activity"] = below / (len(volumes) - 1)
        else:
            parts["activity"] = 0.5
        parts["scanner"] = 1 - c.scan_rank / max(1, c.scan_size - 1) if c.scan_size > 1 else 1.0
        c.parts = parts
        c.score = sum(w.get(k, 0.0) * v for k, v in parts.items())
    return sorted(candidates, key=lambda c: (-c.score, c.scan_rank))


# --- The shadow ranking (SHADOW_RANK): scored and logged, it decides nothing ---
#
# A second opinion on the same candidates, made for an algo that only buys: tight spreads count
# more, a rise over weeks counts instead of the last minutes' move either way, less so the
# further the stock already ran up today, and a company whose sales shrink loses points. From a look
# at 393 real buys (2026-11-24..12-24), the same trades it was made on, so it proves nothing: the log
# is for comparing both rankings on later days. Its daily bars and company figures are read by a task
# of their own (_shadow_loop): the scan never waits for them, and until they are there they count as unknown.
SHADOW_RANK = os.environ.get("TTR_SHADOW_RANK", "1") != "0"  # never in the backtester (runner)
SHADOW_WEIGHTS = {
    "cost": 0.35,
    "move": 0.15,
    "uptrend": 0.20,
    "surge": 0.10,
    "activity": 0.08,
    "scanner": 0.12,
}
SHADOW_SALES_PENALTY = 0.10  # off the score when sales are lower than a year ago
SHADOW_TREND_DAYS = 20
SHADOW_RANGE_DAYS = 14
SHADOW_RETRY_SECONDS = (
    300  # before a name is asked for again (IB refuses the same request within 15 s)
)


@dataclass
class ShadowFacts:
    """What the shadow ranking knows of a stock today; None = unknown."""

    trend: float | None = None  # return over SHADOW_TREND_DAYS sessions up to yesterday's close
    day_range: float | None = None  # mean daily high-low over the close
    open: float | None = None  # today's first price
    sales_growth: float | None = None  # last quarter's sales against the same quarter a year ago
    days_read: bool = False  # answered, whatever is in it: a new listing has no 20-day trend
    figures_read: bool = False
    asked_at: float | None = None  # clock.monotonic() of the last read


def shadow_facts(
    days: list[dict], figures: dict | None, today: str, known: ShadowFacts | None = None
) -> ShadowFacts:
    """From daily bars (oldest first, today's last while the market is open) and the company's figures
    ({} = it has none). What wasn't answered ([] / None) stays as it was ``known``."""
    facts = replace(known) if known else ShadowFacts()
    if figures is not None:
        facts.figures_read = True
        facts.sales_growth = (figures.get("growth") or {}).get("revenue")
    if not days:
        return facts
    facts.days_read = True
    before = [b for b in days if b["date"][:10] < today and b.get("close")]
    if len(before) > SHADOW_TREND_DAYS:
        facts.trend = before[-1]["close"] / before[-1 - SHADOW_TREND_DAYS]["close"] - 1
        ranges = [(b["high"] - b["low"]) / b["close"] for b in before[-SHADOW_RANGE_DAYS:]]
        facts.day_range = sum(ranges) / len(ranges) or None
    facts.open = next((b["open"] for b in days if b["date"][:10] == today and b.get("open")), None)
    return facts


def shadow_uptrend(facts: ShadowFacts, price: float | None) -> tuple[float, float | None]:
    """The part in [0, 1], and today's run since the open in daily ranges. 0.5 = no trend or unknown;
    a rise over the weeks (in units of what the stock's daily range makes likely) lifts it, a run-up
    of a whole daily range since today's open takes 0.5 off."""
    part, run = 0.5, None
    if facts.trend is not None and facts.day_range:
        part += 0.5 * math.tanh(facts.trend / (facts.day_range * math.sqrt(SHADOW_TREND_DAYS)))
    if price and facts.open and facts.day_range:
        run = (price / facts.open - 1) / facts.day_range
        part -= 0.5 * _unit(run)
    return _unit(part), run


def shadow_rank(
    ranked: list[RankCandidate], facts: dict[str, ShadowFacts], prices: dict[str, float]
) -> list[tuple[RankCandidate, float, float, float | None]]:
    """(candidate, shadow score, uptrend part, run since the open), best first. The other parts are
    the live ranking's own, so call it after rank_score; it changes nothing on the candidates."""
    out = []
    for c in ranked:
        f = facts.get(c.symbol) or ShadowFacts()
        uptrend, run = shadow_uptrend(f, prices.get(c.symbol))
        parts = c.parts | {"uptrend": uptrend}
        score = sum(w * parts.get(k, 0.5) for k, w in SHADOW_WEIGHTS.items())
        if f.sales_growth is not None and f.sales_growth < 0:
            score -= SHADOW_SALES_PENALTY
        out.append((c, score, uptrend, run))
    return sorted(out, key=lambda x: (-x[1], x[0].scan_rank))


def describe_rank(c: RankCandidate) -> str:
    """One candidate for the log: score, spread, range/spread, trend, surge."""
    bits = [f"{c.symbol} {c.score:.2f}"]
    if c.spread_bps is not None:
        bits.append(f"spr {c.spread_bps:.1f}bp")
    if c.range_bps is not None and c.spread_bps:
        bits.append(f"rng {c.range_bps / c.spread_bps:.1f}x")
    if c.trend_bps is not None:
        bits.append(f"5m {c.trend_bps:+.0f}bp")
    if c.mid_move_bps is not None:
        bits.append(f"60s {c.mid_move_bps:+.1f}bp")
    if c.surge is not None:
        bits.append(f"vol {c.surge:.1f}x")
    return " ".join(bits)


def imbalance_side(
    samples: deque, threshold: float | None = None, last_min: float | None = None
) -> int:
    """+1 long or -1 short when the book has leaned hard for a full window (the
    deque's maxlen) and still does; 0 otherwise. Defaults are the entry test."""
    threshold = ENTER_IMBALANCE if threshold is None else threshold
    last_min = ENTER_LAST_MIN if last_min is None else last_min
    if len(samples) < (samples.maxlen or IMBALANCE_WINDOW):
        return 0
    mean = sum(samples) / len(samples)
    if mean >= threshold and samples[-1] >= last_min:
        return 1
    if mean <= -threshold and samples[-1] <= -last_min:
        return -1
    return 0


class TopTradeRateAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="top_trade_rate")
        self.watching: dict[str, Watch] = {}  # symbols whose book is being polled
        self._last_watched: dict[str, float] = {}  # when each symbol's turn last came
        self.active_positions: dict[str, ActivePosition] = {}
        self.cooldowns: dict[str, datetime] = {}
        self.contract_info: dict[str, dict] = {}  # symbol -> /market/contract data
        self.daily_pnl: float = 0.0
        self._pnl_date = None
        self._pnl_loaded = False  # daily_pnl has been read from today's fills
        self._running = False
        self._flatten_requested = False  # Stop & flatten, rather than the session ending
        # Trades saved by an earlier run, not yet journaled or seen still held.
        self._offline_trades: dict[str, ActivePosition] = {}
        self._saved_open_trades: str | None = None
        # Held positions whose book is read for the flip exit: symbol -> recent reads.
        self.guarding: dict[str, deque] = {}
        self._last_guarded: dict[str, float] = {}
        # One exit decision at a time: the depth loop (flip exit) and the
        # monitor loop both cancel and place a position's exit orders.
        self._manage_lock = asyncio.Lock()
        self._paper: bool | None = None  # paper account (no daily loss limit); None: not known yet
        self._book_writer = None
        # Ranking (RANK_DEPTH): the scanner's names, their sampled quotes, the
        # bars read for them this scan, and when each one's depth turn began.
        self.scan_symbols: list[str] = []
        self.mids = MidTracker()
        self._quotes: dict[str, tuple[float, float]] = {}
        self._bars: dict[str, list[dict]] = {}
        self._turn_started: dict[str, float] = {}
        self._open_turns: set[str] = set()  # turns logged as started, not yet as ended
        self.ranked: list[RankCandidate] = []
        self._rank_time: float | None = None  # this scan's ranking, logged after the depth lines
        self._shadow_day = ""
        self._shadow: dict[str, ShadowFacts] = {}  # today's names, for the shadow ranking

    async def close(self) -> None:
        if self._book_writer:
            self._book_writer.close()
        await self.backend.aclose()

    # --- backend HTTP ---

    async def fetch_top_trade_rate(self, limit: int = 20) -> list[str]:
        data = await self.backend.get("/watchlist/top-trade-rate", params={"limit": limit})
        if not data or not data.get("success"):
            return []
        symbols = dict.fromkeys(data["data"].get("symbols", []))
        return [s for s in symbols if s.upper() not in EXCLUDE]

    # --- gating ---

    @staticmethod
    def _block_end(now: datetime) -> datetime | None:
        """End of the run of enabled sessions ``now`` is in: its session's end,
        extended across each following session that is also enabled (RTH+EXT
        on a normal day: 20:00). None when the current session isn't enabled
        (or the market is closed)."""
        if market_session(now) not in SESSIONS:
            return None
        end = session_end(now)
        for _ in range(20):  # at most a week of back-to-back sessions
            if end is None or market_session(end) not in SESSIONS:
                break
            end = session_end(end)
        return end

    def _entries_allowed(self) -> tuple[bool, str]:
        now = now_ny()
        name = market_session(now)
        end = self._block_end(now)
        if end is None:
            return False, f"{name} session not enabled (sessions={','.join(sorted(SESSIONS))})"
        if now >= end - timedelta(minutes=NO_ENTRY_BEFORE_CLOSE_MINUTES):
            return False, f"within {NO_ENTRY_BEFORE_CLOSE_MINUTES}m of the {end:%H:%M} session end"
        change = session_end(now)
        if now >= change - timedelta(minutes=NO_ENTRY_BEFORE_SESSION_CHANGE_MINUTES):
            return False, (
                f"within {NO_ENTRY_BEFORE_SESSION_CHANGE_MINUTES}m of the {change:%H:%M} session change"
            )
        return True, name

    def _time_to_flatten(self) -> bool:
        """Close everything when the enabled block is about to end (or we hold
        positions in a session that isn't enabled), never while the market is
        closed — nothing could execute then."""
        now = now_ny()
        if market_session(now) == "CLOSED":
            return False
        end = self._block_end(now)
        return end is None or now >= end - timedelta(minutes=FLATTEN_BEFORE_CLOSE_MINUTES)

    def _in_cooldown(self, symbol: str) -> bool:
        expiry = self.cooldowns.get(symbol)
        return expiry is not None and now_ny() < expiry

    def _reset_daily_pnl_if_needed(self) -> None:
        today = now_ny().date()
        if self._pnl_date != today:
            self._pnl_date = today
            self.daily_pnl = 0.0
            self._pnl_loaded = False
            log("daily P&L reset")

    async def _load_daily_pnl(self) -> bool:
        """Set daily_pnl from today's fills, so the loss limit survives restarts
        and counts manual closes and real fees. False when it has never been
        read; a failed read later keeps the running total."""
        execs = await self.backend.executions()
        if execs is None:
            return self._pnl_loaded
        realized = realized_today(execs)
        if not self._pnl_loaded:
            log(f"today's realized P&L from fills: {realized:+.2f}")
        self.daily_pnl, self._pnl_loaded = realized, True
        return True

    async def _held_symbols(self) -> set[str] | None:
        """Symbols with a live broker position (any client), to block re-entry; None when
        they can't be read: nothing is entered then."""
        positions = await self.backend.positions_or_none()
        if positions is None:
            return None
        return {sym for sym, p in positions.items() if (p.get("position") or 0) != 0}

    async def _contract(self, symbol: str) -> dict | None:
        """Cached /market/contract lookup (stock type, industry category)."""
        if symbol not in self.contract_info:
            info = await self.backend.contract_info(symbol)
            if info is None:
                return None  # don't cache failures; retry next scan
            self.contract_info[symbol] = info
        return self.contract_info[symbol]

    # --- startup reconciliation ---

    async def _reconcile_existing_positions(self) -> None:
        """Adopt any positions of ours (long or short) still at the broker so we
        don't double up on restart, and ensure each has a protective stop."""
        positions = await self.backend.owned_positions_answered()
        listed = (await self.backend.open_orders_answered()) if positions else []
        # Its own orders only: one placed by hand protects other shares.
        open_orders = [o for o in listed if o.get("orderRef") == ORDER_REF]

        for symbol, item in positions.items():
            held = int(item.get("position") or 0)
            if not held:
                continue
            side = 1 if held > 0 else -1
            exit_action = "SELL" if side > 0 else "BUY"
            shares = abs(held)
            entry = float(item.get("avgCost") or item.get("marketPrice") or 0.0)

            stop = next(
                (
                    o
                    for o in open_orders
                    if o["symbol"] == symbol
                    and o["action"] == exit_action
                    and o["orderType"] in ("STP", *TRAIL_ORDER_TYPES)
                ),
                None,
            )
            is_trail = bool(stop and stop["orderType"] in TRAIL_ORDER_TYPES)
            # A resting exit limit is a broker take-profit from a previous run:
            # keep the position broker-managed so the software ladder doesn't
            # bank the same half again.
            tp = next(
                (
                    o
                    for o in open_orders
                    if o["symbol"] == symbol
                    and o["action"] == exit_action
                    and o["orderType"] == "LMT"
                ),
                None,
            )
            pos = ActivePosition(
                symbol=symbol,
                side=side,
                shares=shares,
                entry_price=entry,
                entry_time=now_ny(),
                last_market_price=float(item.get("marketPrice") or entry),
                hard_stop_id=stop["orderId"] if (stop and not is_trail) else None,
                trailing_id=stop["orderId"] if is_trail else None,
                trailing_placed=is_trail,
                # Treat an adopted trail as already at the widest width so we
                # leave its (unknown) trail alone rather than re-placing it.
                trail_pct=TRAIL_MAX_PCT if is_trail else 0.0,
                native=tp is not None,
                tp_id=tp["orderId"] if tp else None,
                tp_price=float(tp.get("limitPrice") or 0.0) if tp else 0.0,
                tp_remaining=int(tp.get("remaining") or tp.get("quantity") or 0) if tp else 0,
                adjust_trigger=float(tp.get("limitPrice") or 0.0)
                if tp
                else _ladder_adjust(stop, "triggerPrice"),
                adjust_stop=_ladder_adjust(stop, "adjustedStopPrice"),
                # The ladder starts from the stop IB holds (it may be at break-even or locked).
                stop_at=float(stop.get("auxPrice") or 0.0)
                if stop and not is_trail and EXIT_LADDER
                else 0.0,
            )

            if stop is None and entry > 0:
                stop_price = pos.stop_level()
                pos.hard_stop_id = await self.backend.place_stop(
                    symbol, shares, stop_price, pos.exit_action
                )
                log(
                    f"[{symbol}] adopted {held} @ {entry:.2f}; placed missing hard stop @ {stop_price:.2f}"
                )
            else:
                kind = "trailing" if is_trail else "stop"
                log(f"[{symbol}] adopted {held} @ {entry:.2f}; existing {kind} order")

            self.active_positions[symbol] = pos

    # --- entry flow ---

    async def _minute_bars(self, symbol: str) -> list[dict]:
        rth = market_session(now_ny()) == "RTH"
        return await self.backend.history(symbol, VOL_BAR_SIZE, VOL_DURATION, use_rth=rth)

    async def _vol30(self, symbol: str) -> tuple[float, float] | None:
        """(realized 30-min volatility, last close): stdev of 1-min returns over
        the window, scaled by sqrt(30). None without enough bars. Reuses the
        bars the ranking read this scan."""
        bars = self._bars.pop(symbol, None)
        if bars is None:
            bars = await self._minute_bars(symbol)
        closes = [b["close"] for b in bars[-VOL_WINDOW_BARS:] if b.get("close")]
        if len(closes) < VOL_MIN_BARS:
            return None
        rets = [closes[i] / closes[i - 1] - 1.0 for i in range(1, len(closes))]
        mean = sum(rets) / len(rets)
        return (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5 * 30**0.5, closes[-1]

    async def _allowed_contract(self, symbol: str) -> bool:
        """Stock type and listing venue pass the universe guard."""
        info = await self._contract(symbol)
        stock_type, venue = (info or {}).get("stockType"), (info or {}).get("primaryExchange")
        if stock_type and stock_type not in ALLOWED_STOCK_TYPES:
            return False
        return venue not in EXCLUDED_EXCHANGES

    async def _prepare_watch(self, symbol: str) -> Watch | None:
        """Everything an entry needs, computed before the signal so that the
        signal can act at once. None when the symbol can't be traded now."""
        if not await self._allowed_contract(symbol):
            return None
        read = await self._vol30(symbol)
        if read is None:
            log(f"[{symbol}] skip: not enough bars for its stop width")
            self._back_off(symbol, NO_BARS_COOLDOWN_MINUTES)
            return None
        vol30, price = read
        if price < MIN_PRICE:
            return None
        # Vol-scaled stop width, then risk-based sizing: equal dollar risk per
        # trade (RISK_PER_TRADE / stop distance), capped by MAX_NOTIONAL.
        stop_pct = min(max(STOP_VOL_MULT * vol30, MIN_STOP_PCT), MAX_STOP_PCT)
        risk = RISK_PER_TRADE * (1.0 if market_session(now_ny()) == "RTH" else EXT_RISK_FACTOR)
        size = await self.backend.size_today()
        most = MAX_NOTIONAL * min(size, 1)  # a cap: a larger size doesn't raise it
        shares = min(int(risk * size / (price * stop_pct)), int(most // price))
        if shares < MIN_SHARES:
            return None
        trade_risk = shares * price * stop_pct
        if MAX_FEE_RISK * trade_risk < 2 * FEE_PER_ORDER:
            log(
                f"[{symbol}] skip: ${2 * FEE_PER_ORDER:.2f} round-trip fees > "
                f"{MAX_FEE_RISK:.0%} of ${trade_risk:.2f} risk"
            )
            return None
        info = self.contract_info.get(symbol) or {}
        return Watch(symbol, price, shares, stop_pct, vol30, info.get("category"))

    def _pause_entries(self, why: str) -> None:
        log(f"entries paused: {why}")
        self.watching = {}

    async def _entry_blocker(self) -> str | None:
        """Why no new position may open right now, or None."""
        allowed, why = self._entries_allowed()
        if not allowed:
            return why
        if not await self.backend.market_data_live():
            return "market data not live (competing session?)"
        if await self._loss_limit_applies() and self.daily_pnl <= DAILY_LOSS_LIMIT:
            return f"daily loss limit reached ({self.daily_pnl:+.2f} <= {DAILY_LOSS_LIMIT})"
        return None

    async def _loss_limit_applies(self) -> bool:
        """The daily loss limit is for live accounts: off when the backend
        reports a paper account. Unknown counts as live."""
        if self._paper is None:
            health = await self.backend.get("/health")
            mode = (health or {}).get("mode")
            if mode:
                self._paper = mode == "paper_trading"
                log(f"account mode {mode}: daily loss limit {'off' if self._paper else 'on'}")
        return not self._paper

    async def refresh_watch(self, symbols: list[str]) -> None:
        """Pick the scanner symbols whose books are read on the depth lines that
        the flip exit leaves free: the best ranked in turns (RANK_DEPTH), or
        least recently watched first."""
        if not await self._load_daily_pnl() and await self._loss_limit_applies():
            self._pause_entries("can't read today's fills for the daily loss limit")
            return
        blocker = await self._entry_blocker()
        if blocker:
            self._pause_entries(blocker)
            return
        held = await self._held_symbols()
        if held is None:
            return
        eligible = [
            s
            for s in symbols
            if s not in self.active_positions and s not in held and not self._in_cooldown(s)
        ]
        # The universe guard before the ranking, so a name that can't be
        # traded never takes one of the top places (contract facts are cached).
        allowed = await asyncio.gather(*(self._allowed_contract(s) for s in eligible))
        eligible = [s for s, ok in zip(eligible, allowed, strict=True) if ok]
        lines = DEPTH_LINES - len(self.guarding)
        if RANK_DEPTH and lines > 0:
            order = await self._ranked_order(eligible, symbols)
        else:
            order = sorted(eligible, key=lambda s: self._last_watched.get(s, 0.0))  # keeps rank
        watching: dict[str, Watch] = {}
        refused: set[str] = set()
        for symbol in order:
            if len(watching) >= lines:
                break
            if symbol not in self.watching:  # a new turn starts
                self._last_watched[symbol] = clock.monotonic()
                self._turn_started[symbol] = clock.monotonic()
                self._start_turn(symbol)
            watch = await self._prepare_watch(symbol)
            if watch:
                if symbol in self.watching:  # still watched: its window stays valid
                    watch.samples = self.watching[symbol].samples
                    watch.calm = self.watching[symbol].calm
                watching[symbol] = watch
            else:
                refused.add(symbol)
        self._end_turns(set(watching), held, set(symbols), refused)
        self.watching = watching
        if self._rank_time is not None:
            self._log_rank(self._rank_time)
            self._log_shadow(self._rank_time)
            self._rank_time = None
        self._bars.clear()  # only this scan's bars may stand in for a fresh read
        log(
            f"scanner {len(symbols)}, eligible {len(eligible)} | watching depth: "
            f"{', '.join(watching) or '(none)'} | active={len(self.active_positions)}"
            + (f" | guarding: {', '.join(self.guarding)}" if self.guarding else "")
        )

    def _start_turn(self, symbol: str) -> None:
        """Log the new turn (arm "-": the turns file keeps the column of the warm-up A/B
        that ran 11-30..12-01, so its readers and the file's header stay as they were)."""
        self._open_turns.add(symbol)
        self._log_turn(symbol, "-", "turn")

    def _end_turns(
        self, still: set[str], held: set[str], scanned: set[str], refused: set[str]
    ) -> None:
        """Log an "end" row, with why, for every watch that is over, so the
        watches' real length can be checked (turn_age_s = its length)."""
        for symbol in sorted(self._open_turns - still):
            if symbol in self.active_positions or symbol in held:
                why = "entered"
            elif self._in_cooldown(symbol):
                why = "cooldown"
            elif symbol not in scanned:
                why = "off scanner"
            elif symbol in refused or not any(c.symbol == symbol for c in self.ranked):
                why = "dropped"  # refused by _prepare_watch or the universe guard
            else:
                why = "outranked"
            self._log_turn(symbol, "-", f"end: {why}")
            self._open_turns.discard(symbol)

    def _end_session_turns(self) -> None:
        """Outside the enabled sessions nothing is watched: log an "end" row for the watches the
        session's end cut off (12-02..12-03: they had none, so a span read from the turns file
        ran on to the name's next turn, often the next day)."""
        for symbol in sorted(self._open_turns):
            self._log_turn(symbol, "-", "end: session end")
        self._open_turns.clear()
        self.watching = {}

    def _log_turn(self, symbol: str, arm: str, event: str, mean: float | None = None) -> None:
        try:
            run_logger.append_csv(
                "top_trade_rate_turns",
                {
                    "ts": now_ny().isoformat(timespec="seconds"),
                    "symbol": symbol,
                    "arm": arm,
                    "event": event,
                    "turn_age_s": round(clock.monotonic() - self._turn_started.get(symbol, 0)),
                    "imbalance_mean": None if mean is None else round(mean, 3),
                },
            )
        except OSError as e:
            log(f"[{symbol}] turn log write failed: {e}")

    async def _ranked_order(self, eligible: list[str], symbols: list[str]) -> list[str]:
        """Eligible symbols in the order they should get depth: best score
        first. Each scan the lines go to the best-ranked names of that
        minute's scanner list, so a watch lasts as long as its name stays at
        the top (its reads carry over) and ends as soon as it doesn't."""
        ranked = await self._rank(eligible, symbols)
        if ranked:
            log("rank: " + " | ".join(describe_rank(c) for c in ranked[:RANK_TOP]))
        return [c.symbol for c in ranked]

    async def _rank(self, eligible: list[str], symbols: list[str]) -> list[RankCandidate]:
        """Score the eligible scanner names (see the ranking section below) from their bars
        and sampled quotes, best first; the bars are kept for _vol30."""
        if not eligible:
            self.ranked = []
            return []
        limit = asyncio.Semaphore(RANK_HISTORY_CONCURRENCY)

        async def bars_of(symbol: str) -> list[dict]:
            async with limit:
                return await self._minute_bars(symbol)

        missing = [s for s in eligible if s not in self._quotes]
        if missing:  # first scan: no samples yet
            await self._sample_quotes(missing)
        all_bars = await asyncio.gather(*(bars_of(s) for s in eligible))
        now = now_ny().timestamp()
        candidates = []
        for symbol, bars in zip(eligible, all_bars, strict=True):
            self._bars[symbol] = bars
            last = next((b["close"] for b in reversed(bars) if b.get("close")), None)
            if last is not None and last < MIN_PRICE:
                continue  # below the price floor: never watched, so never ranked
            stats = rank_bar_stats(bars)
            quote = self._quotes.get(symbol)
            spread = None
            if quote:
                bid, ask = quote
                spread = (ask - bid) / ((ask + bid) / 2) * 1e4
            candidates.append(
                RankCandidate(
                    symbol=symbol,
                    scan_rank=symbols.index(symbol) if symbol in symbols else len(symbols),
                    scan_size=len(symbols),
                    spread_bps=spread,
                    **stats,
                    mid_move_bps=self.mids.move_bps(symbol, now),
                )
            )
        self.ranked = rank_score(candidates)
        self._rank_time = now  # logged once refresh_watch has given out the depth lines
        return self.ranked

    def _log_rank(self, now: float) -> None:
        """One row per ranked name and scan (logs/top_trade_rate_rank.csv), so
        whether high-ranked names really moved, and rose, can be measured.
        ``watched`` = among the top RANK_TOP; ``depth`` = given a depth line this scan
        (with one line, at most one name: 12-04, a study of watched time read the top 6
        as watched); ``ny`` = ``time`` in New York, as the turns file and journal stamp."""
        stamp = datetime.fromtimestamp(now, UTC)
        for position, c in enumerate(self.ranked):
            quote = self._quotes.get(c.symbol)
            run_logger.append_csv(
                "top_trade_rate_rank",
                {
                    "time": stamp.isoformat(),
                    "ny": stamp.astimezone(NY).isoformat(timespec="seconds"),
                    "symbol": c.symbol,
                    "position": position,
                    "score": round(c.score, 4),
                    **{f"p_{k}": round(v, 4) for k, v in c.parts.items()},
                    "scan_rank": c.scan_rank,
                    "spread_bps": _round(c.spread_bps, 2),
                    "range_bps": _round(c.range_bps, 2),
                    "sigma_bps": _round(c.sigma_bps, 2),
                    "dollar_volume": _round(c.dollar_volume, 0),
                    "trend_bps": _round(c.trend_bps, 2),
                    "surge": _round(c.surge, 3),
                    "mid_move_bps": _round(c.mid_move_bps, 2),
                    "mid": round((quote[0] + quote[1]) / 2, 4) if quote else "",
                    "watched": int(position < RANK_TOP),
                    "depth": int(c.symbol in self.watching),
                },
            )

    def _log_shadow(self, now: float) -> None:
        """One row per ranked name and scan (logs/top_trade_rate_shadow.csv): the shadow ranking's place
        and score beside the live ones; ``time`` is the rank file's. Trading never depends on it."""
        if not SHADOW_RANK or not self.ranked:
            return
        try:
            mids = {s: (bid + ask) / 2 for s, (bid, ask) in self._quotes.items()}
            stamp = datetime.fromtimestamp(now, UTC)
            live = {c.symbol: i for i, c in enumerate(self.ranked)}
            facts = self._shadow_today()
            for position, (c, score, uptrend, run) in enumerate(
                shadow_rank(self.ranked, facts, mids)
            ):
                f = facts.setdefault(c.symbol, ShadowFacts())  # new names: _shadow_loop reads them
                run_logger.append_csv(
                    "top_trade_rate_shadow",
                    {
                        "time": stamp.isoformat(),
                        "ny": stamp.astimezone(NY).isoformat(timespec="seconds"),
                        "symbol": c.symbol,
                        "position": position,
                        "score": round(score, 4),
                        "live_position": live[c.symbol],
                        "live_score": round(c.score, 4),
                        "p_uptrend": round(uptrend, 4),
                        "trend": _round(f.trend, 4),
                        "day_range": _round(f.day_range, 4),
                        "run_today": _round(run, 3),
                        "sales_growth": _round(f.sales_growth, 4),
                        "spread_bps": _round(c.spread_bps, 2),
                        "mid": _round(mids.get(c.symbol), 4),
                        "depth": int(c.symbol in self.watching),
                    },
                )
        except Exception as e:
            log(f"shadow ranking not logged: {type(e).__name__}: {e}")

    def _shadow_today(self) -> dict[str, ShadowFacts]:
        """Today's facts; a new day starts empty."""
        today = now_ny().date().isoformat()
        if today != self._shadow_day:
            self._shadow_day, self._shadow = today, {}
        return self._shadow

    async def _shadow_read(self) -> bool:
        """Read one ranked name that still lacks something; False when there is none to ask for now.
        Today's open can't be there before 9:30: a name read earlier is read again after it."""
        facts, now = self._shadow_today(), clock.monotonic()
        opened = now_ny().time() >= time(9, 30)  # still true after the close
        for symbol in [c.symbol for c in self.ranked]:
            f = facts.get(symbol)
            if f is None or (f.days_read and f.figures_read and (f.open or not opened)):
                continue
            if f.asked_at is None or now - f.asked_at >= SHADOW_RETRY_SECONDS:
                break
        else:
            return False
        f.asked_at = now
        day = self._shadow_day
        days = await self.backend.history(symbol, "1 day", "2 M", use_rth=True)
        answer = await self.backend.get(f"/fundamentals/{symbol}", unknown={})
        figures = answer and answer.get("data")  # {}: no figures; None: not answered
        facts[symbol] = shadow_facts(days, figures, day, f)
        return True

    async def _shadow_loop(self) -> None:
        """The shadow ranking's daily bars and company figures, one name at a time."""
        while self._running and SHADOW_RANK:
            try:
                again = await self._shadow_read()
            except Exception as e:
                log(f"shadow ranking: read failed: {type(e).__name__}: {e}")
                again = False
            await asyncio.sleep(1 if again else 15)  # one name a second

    async def _sample_quotes(self, symbols: list[str]) -> None:
        """One quote per symbol: the ranking's spread and mid history."""
        datas = await asyncio.gather(
            *(self.backend.get(f"/market/quote/{s}", quiet=True) for s in symbols)
        )
        now = now_ny().timestamp()
        for symbol, data in zip(symbols, datas, strict=True):
            quote = (data or {}).get("data") if (data or {}).get("success") else None
            bid, ask = (quote or {}).get("bid"), (quote or {}).get("ask")
            if quote and quote.get("live", True) and bid and ask and 0 < bid < ask:
                self._quotes[symbol] = (bid, ask)
                self.mids.add(symbol, now, bid, ask)

    async def _quote_loop(self) -> None:
        while self._running:
            try:
                if RANK_DEPTH and market_session(now_ny()) in SESSIONS and self.scan_symbols:
                    held = set(self.active_positions)
                    names = [s for s in self.scan_symbols if s not in held][:RANK_QUOTE_MAX]
                    await self._sample_quotes(names)
                    keep = set(names)
                    self.mids.forget(keep)
                    self._quotes = {s: q for s, q in self._quotes.items() if s in keep}
            except Exception as e:
                log(f"quote loop error: {e}")
            await asyncio.sleep(RANK_QUOTE_SECONDS)

    def refresh_guard(self) -> None:
        """Pick the held positions whose book is read for the flip exit: up to
        FLIP_LINES of them, those in profit (and fresh entries) first, then
        least recently read."""
        if not FLIP_EXIT or market_session(now_ny()) != "RTH":
            self.guarding = {}
            return
        held = [p for p in self.active_positions.values() if not p.soft]
        now = now_ny()
        held.sort(
            key=lambda p: (
                # In profit, or just entered (its price isn't known yet), first.
                (now - p.entry_time).total_seconds() > FLIP_FRESH_SECONDS
                and p.gain(p.last_market_price or p.entry_price) <= 0,
                self._last_guarded.get(p.symbol, 0.0),
            )
        )
        guarding: dict[str, deque] = {}
        for pos in held[: max(0, min(FLIP_LINES, DEPTH_LINES))]:
            self._last_guarded[pos.symbol] = clock.monotonic()
            guarding[pos.symbol] = self.guarding.get(pos.symbol) or deque(maxlen=FLIP_WINDOW)
        self.guarding = guarding
        # Entry watches beyond the lines that are left give way.
        for symbol in list(self.watching)[max(0, DEPTH_LINES - len(guarding)) :]:
            del self.watching[symbol]

    def _record_book(self, symbol: str, book: dict, imbalance: float) -> None:
        if not RECORD_BOOKS:
            return
        from backtest.book import TTR_BOOK_DIR, BookWriter, merge_levels

        if self._book_writer is None:
            self._book_writer = BookWriter(TTR_BOOK_DIR)
        bids = merge_levels(book.get("bids"), True, DEPTH_LEVELS)
        asks = merge_levels(book.get("asks"), False, DEPTH_LEVELS)
        now = now_ny()
        self._book_writer.write(
            now.date(), symbol, now.timestamp(), bids[0][0], asks[0][0], imbalance, bids, asks
        )

    async def poll_guarded(self) -> None:
        """One read of every guarded position's book; close on a flip."""
        symbols = [s for s in self.guarding if s in self.active_positions]
        if not symbols:
            return
        books = await asyncio.gather(
            *(self.backend.depth(s, DEPTH_ROWS, quiet=True) for s in symbols)
        )
        for symbol, book in zip(symbols, books, strict=True):
            samples = self.guarding.get(symbol)
            pos = self.active_positions.get(symbol)
            if samples is None or pos is None:
                continue
            imbalance = (
                book_imbalance(book.get("bids"), book.get("asks"), DEPTH_LEVELS, LEVEL_DECAY)
                if book
                else None
            )
            if imbalance is None:
                samples.clear()
                continue
            self._record_book(symbol, book, imbalance)
            samples.append(imbalance)
            if imbalance_side(samples, FLIP_IMBALANCE, FLIP_LAST_MIN) != -pos.side:
                continue
            # What closing now would fetch: the far touch, less both orders' fees.
            touch = (
                max(b["price"] for b in book["bids"])
                if pos.side > 0
                else min(a["price"] for a in book["asks"])
            )
            net = pos.gain(touch) * pos.shares - 2 * FEE_PER_ORDER
            if net > FLIP_MIN_PROFIT:
                await self._exit_on_flip(symbol, sum(samples) / len(samples), net)

    async def _exit_on_flip(self, symbol: str, mean: float, net: float) -> None:
        async with self._manage_lock:
            pos = self.active_positions.get(symbol)
            if pos is None or pos.soft:
                return
            log(
                f"[{symbol}] flip exit: book {mean:+.2f} against the "
                f"{'long' if pos.side > 0 else 'short'} with ~{net:+.2f} to keep"
            )
            await self._close_now(pos, "flip")

    @order_work
    async def _close_now(self, pos: ActivePosition, reason: str) -> None:
        """Close a position at once (caller holds the manage lock): cancel its
        broker exits, then close the symbol; if the close fails, put the
        protective stop back for the shares still held."""
        symbol = pos.symbol
        if await self.backend.exited(
            symbol, pos.shares, pos.tp_id, pos.hard_stop_id, pos.trailing_id
        ):
            self.guarding.pop(symbol, None)
            await self._handle_exit(symbol, pos, self._stop_reason(pos))
            return
        await self._cancel_exits(pos)
        pos.native = False  # broker exits are gone; software manages what's left
        if not await self.backend.close_symbol(symbol, pos.side * pos.shares):
            shares = pos.shares
            if self.backend.close_found_flat(symbol):
                # The account held none: a broker exit filled a moment earlier (ABNB 11-27,
                # SPCX 12-01). A full-size stop now would open the reverse position if it
                # filled. Size it from a fresh read; the next tick records the exit.
                shares = await self._held_shares(pos)
                if shares == 0:
                    log(
                        f"[{symbol}] {reason} close found no position (already flat?); "
                        "no stop re-placed, the next positions read records the exit"
                    )
                    return
            log(
                f"[{symbol}] {reason} close {self.backend.close_outcome(symbol)}; "
                f"re-placing protective stop for {shares} share(s)"
            )
            pos.hard_stop_id = await self.backend.place_stop(
                symbol, shares, self._protective_stop_price(pos), pos.exit_action
            )
            return
        self.guarding.pop(symbol, None)
        await self._handle_exit(symbol, pos, reason, wait_for_fills=True)

    async def _held_shares(self, pos: ActivePosition) -> int:
        """Shares of ``pos``'s side the account holds now, at most ``pos.shares``; ``pos.shares``
        when positions can't be read (unknown isn't flat)."""
        held = await self.backend.positions_or_none()
        if held is None:
            return pos.shares
        signed = int((held.get(pos.symbol) or {}).get("position") or 0)
        return max(0, min(pos.shares, pos.side * signed))

    def _short_time_up(self, pos: ActivePosition) -> bool:
        """ST10: a short past SHORT_TIME_STOP that never reached the break-even
        arm (no trail, no break-even move, no scale-out)."""
        if SHORT_TIME_STOP <= 0 or pos.side > 0 or pos.soft:
            return False
        # The ladder's break-even step comes earlier than this arm: ST10 keeps its +0.5 x stop
        # arm, as it was forward-tested.
        if pos.trailing_placed or pos.scaled_out or (pos.breakeven_moved and not EXIT_LADDER):
            return False
        if (now_ny() - pos.entry_time).total_seconds() < SHORT_TIME_STOP:
            return False
        return pos.gain(pos.best_price) < BREAKEVEN_FRACTION * pos.stop_pct * pos.entry_price

    async def poll_depth(self) -> None:
        """One read of every watched book; enter on the strongest signal."""
        watches = list(self.watching.values())
        if not watches:
            return
        books = await asyncio.gather(
            *(self.backend.depth(w.symbol, DEPTH_ROWS, quiet=True) for w in watches)
        )
        shorts_ok = SHORTS and market_session(now_ny()) == "RTH"
        signals = []
        for watch, book in zip(watches, books, strict=True):
            imbalance = (
                book_imbalance(book.get("bids"), book.get("asks"), DEPTH_LEVELS, LEVEL_DECAY)
                if book
                else None
            )
            if imbalance is None:
                watch.samples.clear()  # the window must be consecutive reads
                watch.failures += 1
                if watch.failures == DEPTH_FAIL_LOG_AFTER:
                    log(f"[{watch.symbol}] no usable depth for {DEPTH_FAIL_LOG_AFTER} polls")
                continue
            watch.failures = 0
            self._record_book(watch.symbol, book, imbalance)
            watch.samples.append(imbalance)
            side = imbalance_side(watch.samples)
            if FRESH_LEAN_BELOW > 0:
                full = len(watch.samples) == IMBALANCE_WINDOW
                if full and abs(sum(watch.samples) / IMBALANCE_WINDOW) < FRESH_LEAN_BELOW:
                    watch.calm = True
                if not watch.calm:
                    side = 0  # leaning since before we looked: not a new lean
            if side > 0 or (side < 0 and shorts_ok):
                signals.append((watch, side))
        if signals:
            watch, side = max(signals, key=lambda sig: abs(sum(sig[0].samples)))
            await self._enter_on_signal(watch, side)
            for other in self.watching.values():
                other.samples.clear()  # stale: the entry took a while
            watch.calm = False  # this lean is spent, whether or not it filled

    async def _enter_on_signal(self, watch: Watch, side: int) -> None:
        symbol = watch.symbol
        mean = sum(watch.samples) / len(watch.samples)
        last = watch.samples[-1]
        log(
            f"[{symbol}] imbalance {mean:+.2f} (last {last:+.2f}) over "
            f"{len(watch.samples)} polls -> {'long' if side > 0 else 'short'}"
        )
        # always, so signals per watch can be read from the turns file with the A/B off too
        self._log_turn(symbol, "-", "signal", mean)
        blocker = await self._entry_blocker()
        if blocker:
            log(f"[{symbol}] entry blocked: {blocker}")
            return
        held = await self._held_symbols()
        if held is None:
            return
        if symbol in self.active_positions or symbol in held:
            self.watching.pop(symbol, None)
            return
        if side < 0 and SKIP_SSR_SHORTS:
            restricted = await self.backend.ssr(symbol)
            if restricted is not False:
                log(
                    f"[{symbol}] short skipped: Rule 201 {'restricted' if restricted else 'unknown'}"
                )
                return
        features = {
            "imbalance": round(mean, 3),
            "imbalance_last": round(last, 3),
            "vol30_pct": round(watch.vol30 * 100, 3),
            "category": watch.category,
        }
        opened = await self._open_position(
            symbol,
            watch.shares,
            watch.price,
            watch.stop_pct,
            features=features,
            category=watch.category,
            side=side,
        )
        if opened or self._in_cooldown(symbol):
            self.watching.pop(symbol, None)
        if opened:
            # Guard the new position from its first second, not from the next
            # scan: a trade often peaks within a minute of its entry.
            self.refresh_guard()

    @staticmethod
    def _native_exits(
        shares: int, limit_price: float, stop_price: float, side: int = 1, spread_half: float = 0.0
    ) -> tuple[dict | None, float, int, float]:
        """Bracket fields for broker-managed exits, priced off the entry limit
        (the worst-case fill): take profit on half at +BREAKEVEN_FRACTION R,
        and at that same price IB turns the stop into a trail that starts at
        break-even after all costs (never the raw entry) and trails
        TRAIL_TIERS[0] R behind the high. A short (SHORT_BE_AT_COST) converts a tick
        past the all-cost line instead; its take-profit stays at +BREAKEVEN_FRACTION R.
        Returns (exits | None, take-profit price, take-profit shares, trigger)."""
        if not NATIVE_EXITS:
            return None, 0.0, 0, 0.0
        r = abs(limit_price - stop_price)
        start = breakeven_stop(limit_price, side, shares, spread_half)
        if EXIT_LADDER:
            # The ladder's first step: at LADDER_BE_R past the break-even line IB moves the stop
            # there (a plain stop); the lock and the trail are software moves (_manage_ladder).
            trigger = round(start + side * max(LADDER_BE_R * r, 0.01), 2)
            if round(r, 2) == 0:  # sub-tick R: nothing sensible to adjust
                return None, 0.0, 0, 0.0
            exits = {
                "oca_type": 2,
                "stop_adjust_trigger_price": trigger,
                "stop_adjust_stop_price": start,
            }
            return exits, trigger, scale_out_qty(shares, abs(trigger - limit_price)), trigger
        trigger = round(limit_price + side * BREAKEVEN_FRACTION * r, 2)
        trail = max(0.01, round(TRAIL_TIERS[0][1] * r, 2))
        if trigger == limit_price:  # sub-tick R: nothing sensible to adjust
            return None, 0.0, 0, 0.0
        if side * (trigger - start) <= 0:  # the costs reach past it: convert later
            trigger = round(start + side * 0.01, 2)
        take_profit = trigger
        if side < 0 and SHORT_BE_AT_COST:  # XS1: convert a tick past the all-cost line
            trigger = round(start + side * 0.01, 2)
        exits = {
            "oca_type": 2,  # a take-profit fill shrinks the stop instead of cancelling it
            "stop_adjust_trigger_price": trigger,
            "stop_adjust_stop_price": start,
            "stop_adjust_trailing_amount": trail,
        }
        # A position too small to scale out of just rides the adjustable stop.
        tp_qty = scale_out_qty(shares, abs(take_profit - limit_price))
        return exits, take_profit, tp_qty, trigger

    async def _place_take_profit(
        self, symbol: str, qty: int, price: float, oca_group: str | None, action: str = "SELL"
    ) -> int | None:
        """Resting half-size take-profit in the stop's OCA group (type 2), so
        its fill shrinks the stop to the runner. It can't be a bracket child:
        TWS resizes attached orders to the parent's quantity. Without the
        group the stop wouldn't shrink and could over-sell, so skip it."""
        if not qty:
            return None
        if not oca_group:
            log(
                f"[{symbol}] no OCA group reported for the stop; riding the stop without a take-profit"
            )
            return None
        result = await self.backend.place_limit(
            symbol, action, qty, price, wait_fill=False, oca_group=oca_group, oca_type=2
        )
        order_id = (result or {}).get("orderId")
        if order_id is None:
            log(f"[{symbol}] take-profit placement failed; riding the stop")
        return order_id

    def _back_off(self, symbol: str, minutes: int) -> None:
        self.cooldowns[symbol] = max(
            self.cooldowns.get(symbol, now_ny()), now_ny() + timedelta(minutes=minutes)
        )

    @order_work
    async def _open_position(
        self,
        symbol: str,
        shares: int,
        ref_price: float,
        stop_pct: float = HARD_STOP_PCT,
        features: dict | None = None,
        category: str | None = None,
        side: int = 1,
    ) -> bool:
        """Bracket entry; True when a position was opened."""
        session = market_session(now_ny())
        if session != "RTH":
            if side < 0:
                log(f"[{symbol}] no short entries outside RTH")
                return False
            return await self._open_soft(
                symbol, shares, ref_price, stop_pct, session, features, category
            )
        # Price the entry off the far touch (crossing it fills deterministically);
        # fall back to last-price + slippage buffer. A book
        # wider than MAX_SPREAD_PCT is a hard skip — the round-trip cost there
        # eats most of the profit trigger.
        quote = await self.backend.quote(symbol)
        if quote and quote.get("live") is False:
            log(f"[{symbol}] entry skipped: quote is {quote.get('data_type')}, not live")
            return False
        spread = quote.get("spread_pct") if quote else None
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(
                f"[{symbol}] entry skipped: spread {spread * 100:.2f}% > {MAX_SPREAD_PCT * 100:.2f}%"
            )
            self._back_off(symbol, SPREAD_COOLDOWN_MINUTES)
            return False
        touch = quote.get("ask" if side > 0 else "bid") if quote else None
        if touch:
            limit_price = round(touch * (1 + side * QUOTE_BUFFER_PCT), 2)
        else:
            limit_price = round(ref_price * (1 + side * LIMIT_SLIPPAGE_PCT), 2)
        # The stop is attached to the entry (one bracket), so it has to be set
        # before the fill: price it off the limit, the worst-case fill. A
        # marketable entry fills at or better than it, so the stop is never
        # looser than the vol-scaled width (at most QUOTE_BUFFER_PCT tighter).
        stop_price = round(limit_price * (1 - side * stop_pct), 2)
        exits, tp_price, tp_qty, trigger = self._native_exits(
            shares, limit_price, stop_price, side, half_spread(quote)
        )
        action, exit_action = ("BUY", "SELL") if side > 0 else ("SELL", "BUY")
        log(
            f"[{symbol}] {action} {shares} marketable-limit @ {limit_price:.2f} "
            f"(ref {ref_price:.2f})"
        )
        result = await self.backend.enter_with_stop(
            symbol, action, shares, limit_price, stop_price, exits=exits
        )
        if result is None:
            log(f"[{symbol}] entry request failed")
            return False

        filled = result["filled"]
        if filled <= 0:
            log(
                f"[{symbol}] entry did not fill ({result.get('status')}); cancelled, "
                f"backing off {UNFILLED_COOLDOWN_MINUTES}m"
            )
            self._back_off(symbol, UNFILLED_COOLDOWN_MINUTES)
            return False
        if filled < shares:
            log(f"[{symbol}] partial fill {filled}/{shares}; managing filled shares")

        fill_price = float(result.get("avgFillPrice") or ref_price)
        hard_stop_id = result["stopOrderId"]
        native = bool(result.get("native"))
        tp_id = (
            await self._place_take_profit(
                symbol, tp_qty, tp_price, result.get("stopOcaGroup"), exit_action
            )
            if native
            else None
        )
        tp_qty = tp_qty if tp_id is not None else 0
        # the trail starts at break-even after all costs (the adjustable stop's new stop price)
        trail_start = (exits or {}).get("stop_adjust_stop_price", limit_price)
        log(
            f"[{symbol}] filled {'long' if side > 0 else 'short'} {filled} @ {fill_price:.2f} | "
            f"vol-scaled stop @ {stop_price:.2f} ({stop_pct * 100:.2f}%)"
            + (
                f" | broker exits: take {tp_qty} @ {tp_price:.2f}, stop -> trail from "
                f"{trail_start:.2f} at {trigger:.2f}"
                if native
                else ""
            )
        )

        self.active_positions[symbol] = ActivePosition(
            symbol=symbol,
            side=side,
            shares=filled,
            entry_price=fill_price,
            entry_time=now_ny(),
            stop_pct=stop_pct,
            last_market_price=fill_price,
            hard_stop_id=hard_stop_id,
            category=category,
            native=native,
            tp_id=tp_id,
            tp_price=tp_price if native else 0.0,
            tp_remaining=tp_qty,
            adjust_trigger=trigger if native else 0.0,
            adjust_stop=float((exits or {}).get("stop_adjust_stop_price") or 0.0)
            if native
            else 0.0,
            half_spread=half_spread(quote),
            features={**(features or {}), "spread_pct": round(spread * 100, 3) if spread else None},
        )
        return True

    @order_work
    async def _open_soft(
        self,
        symbol: str,
        shares: int,
        ref_price: float,
        stop_pct: float,
        session: str,
        features: dict | None,
        category: str | None,
    ) -> bool:
        """Entry outside RTH: a session-routed marketable limit with no broker
        stop (IB stops don't reliably work there); protection is software-
        managed by the monitor."""
        quote = await self.backend.quote(symbol)
        if quote and quote.get("live") is False:
            log(f"[{symbol}] {session} entry skipped: quote is {quote.get('data_type')}, not live")
            return False
        spread = quote.get("spread_pct") if quote else None
        ask = quote.get("ask") if quote else None
        if not ask or spread is None or spread > MAX_SPREAD_PCT_EXT:
            shown = f"{spread * 100:.2f}%" if spread is not None else "n/a"
            log(
                f"[{symbol}] {session} entry skipped: spread {shown} (max {MAX_SPREAD_PCT_EXT * 100:.2f}%)"
            )
            self._back_off(symbol, SPREAD_COOLDOWN_MINUTES)
            return False
        limit_price = round(ask * (1 + QUOTE_BUFFER_PCT), 2)
        log(
            f"[{symbol}] {session} BUY {shares} marketable-limit @ {limit_price:.2f} (ref {ref_price:.2f})"
        )
        result = await self.backend.fill_limit(
            symbol, "BUY", shares, limit_price, **order_flags(session)
        )
        filled = int((result or {}).get("filled") or 0)
        if filled <= 0:
            log(
                f"[{symbol}] {session} entry did not fill; backing off {UNFILLED_COOLDOWN_MINUTES}m"
            )
            self._back_off(symbol, UNFILLED_COOLDOWN_MINUTES)
            return False
        fill_price = float(result.get("avgFillPrice") or limit_price)
        soft_stop = round(fill_price * (1 - stop_pct), 2)
        log(
            f"[{symbol}] {session} filled {filled} @ {fill_price:.2f} | software stop @ "
            f"{soft_stop:.2f} ({stop_pct * 100:.2f}%), trail from entry at "
            f"{fill_price * (1 + BREAKEVEN_FRACTION * stop_pct):.2f}"
        )
        self.active_positions[symbol] = ActivePosition(
            symbol=symbol,
            shares=filled,
            entry_price=fill_price,
            entry_time=now_ny(),
            stop_pct=stop_pct,
            last_market_price=fill_price,
            category=category,
            soft=True,
            soft_stop=soft_stop,
            half_spread=half_spread(quote),
            features={
                **(features or {}),
                "spread_pct": round(spread * 100, 3),
                "session": session,
            },
        )
        return True

    # --- position monitoring ---

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        """A flatten that couldn't close (``runtime.flatten_until_flat``): each position still
        held on its side gets its protective stop back (break-even once ratcheted, else the
        vol-scaled stop), or keeps the stop / trail still working."""
        out: dict[str, str | None] = {}
        for symbol, shares in held.items():
            pos = self.active_positions.get(symbol)
            if pos is None or shares == 0 or (shares > 0) != (pos.side > 0):
                out[symbol] = None
                continue
            out[symbol] = await self.backend.protect(
                symbol, int(abs(shares)), self._protective_stop_price(pos), pos.exit_action
            )
        return out

    @order_work
    async def _flatten_all(self) -> None:
        """End-of-day liquidation of *this algo's* positions only: cancel our
        protective stops then close each symbol we hold. Never uses close-all,
        which would also liquidate other algos' holdings (and orphan their
        stops). Idempotent — re-checks the broker each tick until flat."""
        positions = await self.backend.positions_or_none()
        if positions is None:
            return  # unknown isn't flat: try again next tick
        for symbol, pos in list(self.active_positions.items()):
            if (positions.get(symbol, {}).get("position") or 0) == 0 or await self.backend.exited(
                symbol, pos.shares, pos.tp_id, pos.hard_stop_id, pos.trailing_id
            ):
                # Already flat (stop fired / closed elsewhere); reconcile.
                await self._handle_exit(symbol, pos, self._stop_reason(pos))
                continue

            # Cancel our protective stops first so the closing order doesn't
            # collide with a live stop (which would flip the position).
            await self._cancel_exits(pos)

            session = market_session(now_ny())
            reason = "flatten" if self._flatten_requested else None
            log(
                f"[{symbol}] {reason or 'session-end'} flatten ({session}): "
                f"closing {pos.shares} share(s)"
            )
            if session != "RTH":
                # Market orders aren't accepted outside RTH: cross the touch and
                # keep what doesn't fill (retried next tick) — never abandon it.
                pos.soft = True
                if await self._soft_sell(pos, pos.shares, "session-end", session):
                    await self._handle_exit(
                        symbol, pos, reason or "session-end", wait_for_fills=True
                    )
                continue
            if not await self.backend.close_symbol(symbol, pos.side * pos.shares):
                log(
                    f"[{symbol}] end-of-day close {self.backend.close_outcome(symbol)}; "
                    "will retry next tick"
                )
                continue
            await self._handle_exit(symbol, pos, reason or "eod", wait_for_fills=True)

    async def _cancel_exits(self, pos: ActivePosition) -> None:
        """Cancel every broker exit order of a position (take-profit, stop,
        trail), so a closing order can't collide with one and over-close."""
        for order_id in (pos.tp_id, pos.hard_stop_id, pos.trailing_id):
            await self.backend.cancel(order_id)
        pos.tp_id = pos.hard_stop_id = pos.trailing_id = None
        pos.tp_remaining = 0

    async def monitor_positions(self) -> None:
        async with self._manage_lock:
            await self._monitor_positions()

    async def _monitor_positions(self) -> None:
        self._reset_daily_pnl_if_needed()
        if self._time_to_flatten():
            await self._flatten_all()
            return
        portfolio_by_symbol = await self.backend.positions_or_none()
        if portfolio_by_symbol is None:
            return  # unknown isn't flat: exiting here would cancel live stops

        for symbol, pos in list(self.active_positions.items()):
            port = portfolio_by_symbol.get(symbol)

            if port is None or (port.get("position") or 0) == 0:
                # A just-filled position can be absent from /positions/ for a tick
                # or two. Don't flag it "gone" (which cancels its stop and abandons
                # the position) until it has had time to settle at the broker.
                if (now_ny() - pos.entry_time).total_seconds() < ENTRY_SETTLE_SECONDS:
                    continue
                await self._handle_exit(symbol, pos, self._stop_reason(pos))
                continue

            market_price = float(port.get("marketPrice") or 0.0)
            if market_price <= 0:
                continue
            pos.last_market_price = market_price
            pos.high_price = max(pos.high_price, market_price)
            pos.low_price = min(pos.low_price, market_price)

            session = market_session(now_ny())
            if session != "RTH":
                if not pos.soft:
                    await self._soften(pos, session)
                await self._manage_soft(pos, session, pos.side * int(port.get("position") or 0))
                continue
            if pos.soft:
                await self._harden(pos)

            level = self._protective_stop_price(pos)
            if await self.backend.stop_failed(symbol, pos.side, level, market_price):
                await self._close_now(pos, "stop-failed")
                continue

            if self._short_time_up(pos):
                held = (now_ny() - pos.entry_time).total_seconds() / 60
                log(
                    f"[{symbol}] short time stop: {held:.0f} min without reaching "
                    f"+{BREAKEVEN_FRACTION:g}x stop (best {pos.best_price:.2f}); closing"
                )
                await self._close_now(pos, "time")
                continue

            # P&L from our recorded entry, not IBKR's blended avg cost.
            unrealized = pos.gain(market_price) * pos.shares
            entry_notional = pos.entry_price * pos.shares
            if entry_notional <= 0:
                continue
            pnl_pct = unrealized / entry_notional

            if pos.native:
                await self._manage_native(pos, pos.side * int(port.get("position") or 0), pnl_pct)
                continue

            if EXIT_LADDER:
                await self._manage_ladder(pos, pnl_pct)
                continue

            # All brackets are multiples of this position's vol-scaled stop width.
            if not pos.trailing_placed:
                if pnl_pct >= TRAIL_TRIGGER_FRACTION * pos.stop_pct:
                    await self._graduate_to_trailing(pos, unrealized, pnl_pct)
                elif pnl_pct >= BREAKEVEN_FRACTION * pos.stop_pct and not pos.breakeven_moved:
                    await self._bank_mini_profit(pos, pnl_pct)
            else:
                # Already trailing: widen the trail as the winner runs further.
                await self._maybe_widen_trail(pos, pnl_pct)

    async def _manage_native(self, pos: ActivePosition, broker_qty: int, pnl_pct: float) -> None:
        """Bookkeeping around broker-managed exits; IB does the selling.

        - Take-profit fills show up as the broker position shrinking.
        - Once price has reached the trigger, IB has converted the stop into
          a trail: from then on the software only widens it in tiers.
        """
        if 0 < broker_qty < pos.shares:
            sold = pos.shares - broker_qty
            await self._forget_undersized_stop(pos)
            banked = pos.gain(pos.tp_price) * sold
            self.daily_pnl += banked
            pos.booked_pnl += banked
            pos.shares = broker_qty
            pos.scaled_out = True
            if pos.tp_remaining:
                # The take-profit rests at the adjust trigger: its fill means
                # the price got there, whatever the (slow) polled price showed.
                pos.high_price = max(pos.high_price, pos.tp_price)
                pos.low_price = min(pos.low_price, pos.tp_price)
            pos.tp_remaining = max(0, pos.tp_remaining - sold)
            if pos.tp_remaining == 0:
                pos.tp_id = None  # filled: nothing left to cancel
            log(
                f"[{pos.symbol}] broker take-profit: banked {sold} @ ~{pos.tp_price:.2f} "
                f"({banked:+.2f}) | {pos.shares} riding | dailyPnL={self.daily_pnl:+.2f}"
            )

        if EXIT_LADDER:
            if (
                not pos.breakeven_moved
                and pos.adjust_trigger
                and pos.side * (pos.best_price - pos.adjust_trigger) >= 0
            ):
                # IB moved the stop to the break-even line at the trigger (no request needed): to
                # the level the entry sent it, not one recomputed off the fill, else the lock
                # could replace IB's stop with a looser one.
                pos.breakeven_moved = True
                pos.stop_at = pos.adjust_stop or pos.breakeven_level()
                log(
                    f"[{pos.symbol}] reached {pos.adjust_trigger:.2f}: broker stop at break-even {pos.stop_at:.2f}"
                )
            await self._manage_ladder(pos, pnl_pct)
            return

        if not pos.trailing_placed and pos.side * (pos.best_price - pos.adjust_trigger) >= 0:
            # IB adjusts the stop on touch; the polled price (slow IB portfolio
            # updates) can only tell us later that the trigger was reached.
            # Record what the broker now holds.
            order = await self.backend.order(pos.hard_stop_id) if pos.hard_stop_id else None
            pos.trailing_placed = pos.breakeven_moved = True
            pos.trailing_id, pos.hard_stop_id = pos.hard_stop_id, None
            pos.trail_pct = round(TRAIL_TIERS[0][1] * pos.stop_pct * 100, 2)
            log(
                f"[{pos.symbol}] reached {pos.adjust_trigger:.2f}: broker stop now trails from "
                f"entry (order type {(order or {}).get('orderType', 'unknown')})"
            )
            return

        if pos.trailing_placed:
            await self._maybe_widen_trail(pos, pnl_pct)

    async def _forget_undersized_stop(self, pos: ActivePosition) -> None:
        """A stop smaller than the position (TWS left SNDK's at 10 of 17, 12-22) that has filled
        completely protects nothing more. Forget it before ``shares`` shrinks to what is left, or
        its fill would later read as having closed that too (``BackendClient.exited``)."""
        for name in ("hard_stop_id", "trailing_id"):
            order_id = getattr(pos, name)
            order = await self.backend.order(order_id) if order_id is not None else None
            if (
                order
                and order.get("status") == "Filled"
                and float(order.get("filled") or 0) < pos.shares
            ):
                setattr(pos, name, None)
                log(f"[{pos.symbol}] stop {order_id} filled for fewer shares than were held")

    # --- software-managed protection (outside RTH) ---

    def _current_protection(self, pos: ActivePosition) -> float:
        """The stop level a position is protected at right now (for handing
        it between broker-held and software-held protection)."""
        if pos.soft:
            return pos.soft_stop
        if pos.trailing_placed:
            trail = pos.trail_pct / 100 if pos.trail_pct else TRAIL_TIERS[0][1] * pos.stop_pct
            level = pos.best_price * (1 - pos.side * trail)
            floor = pos.stop_floor(pos.last_market_price or pos.best_price)
            if floor is not None:
                level = max(floor, level) if pos.side > 0 else min(floor, level)
            return round(level, 2)
        return self._protective_stop_price(pos)

    @order_work
    async def _soften(self, pos: ActivePosition, session: str) -> None:
        """RTH -> extended/overnight: broker stops won't work, so cancel every
        broker exit order and protect the position in software at the same
        level."""
        level = self._current_protection(pos)
        await self._cancel_exits(pos)
        pos.native = pos.trailing_placed = False
        pos.soft, pos.soft_stop = True, level
        log(f"[{pos.symbol}] {session}: broker exits cancelled; software stop @ {level:.2f}")

    @order_work
    async def _harden(self, pos: ActivePosition) -> None:
        """Extended/overnight -> RTH: put a real broker stop back at the
        software level; the software ladder (broker orders) takes over."""
        level = pos.soft_stop
        stop_id = await self.backend.place_stop(pos.symbol, pos.shares, level, pos.exit_action)
        if stop_id is None:
            log(f"[{pos.symbol}] RTH: broker stop @ {level:.2f} failed; staying software-managed")
            return
        pos.hard_stop_id = stop_id
        pos.soft = False
        pos.breakeven_moved = pos.gain(level) >= 0
        log(f"[{pos.symbol}] RTH: broker stop @ {level:.2f} replaces the software stop")

    async def _soft_sell(self, pos: ActivePosition, qty: int, reason: str, session: str) -> bool:
        """Close ``qty`` at a touch-crossing limit routed for ``session``. Returns
        True when the whole position is gone; partial fills shrink it."""
        quote = await self.backend.quote(pos.symbol)
        touch = "bid" if pos.side > 0 else "ask"
        price = (quote or {}).get(touch) or (quote or {}).get("last") or pos.last_market_price
        if not price:
            log(f"[{pos.symbol}] {reason}: no price to close at; retrying next tick")
            return False
        limit = round(price * (1 - pos.side * QUOTE_BUFFER_PCT), 2)
        result = await self.backend.fill_limit(
            pos.symbol, pos.exit_action, qty, limit, **order_flags(session)
        )
        filled = int((result or {}).get("filled") or 0)
        if filled <= 0:
            log(
                f"[{pos.symbol}] {reason}: {pos.exit_action} {qty} @ {limit:.2f} unfilled; "
                "retrying next tick"
            )
            return False
        price = float(result.get("avgFillPrice") or limit)
        if filled < pos.shares:
            banked = pos.gain(price) * filled
            self.daily_pnl += banked
            pos.booked_pnl += banked
            pos.shares -= filled
            log(
                f"[{pos.symbol}] {reason}: closed {filled} @ {price:.2f} ({banked:+.2f}); {pos.shares} left"
            )
            return False
        pos.last_market_price = price
        return True

    async def _manage_soft(self, pos: ActivePosition, session: str, broker_qty: int) -> None:
        """Software protection off the live bid, mirroring the RTH broker
        exits: stop; at +0.5x stop (scale out, if on, and) trail from the entry 1x
        stop (widening in tiers) behind the high."""
        if 0 < broker_qty < pos.shares:
            pos.shares = broker_qty  # sold elsewhere (e.g. a fill that raced us)
        quote = await self.backend.quote(pos.symbol)
        if quote and quote.get("live") is False:
            return  # stale price: hold the last trusted stop level, act on nothing
        touch = "bid" if pos.side > 0 else "ask"
        price = (quote or {}).get(touch) or pos.last_market_price
        if not price:
            return
        r = pos.entry_price * pos.stop_pct  # one R per share
        pos.high_price = max(pos.high_price, price)
        pos.low_price = min(pos.low_price, price)
        armed = pos.gain(pos.best_price) >= BREAKEVEN_FRACTION * r
        if armed:
            width_mult = trail_width_mult(pos.gain(pos.best_price) / r)
            trail_stop = pos.best_price - pos.side * width_mult * r
            floor = pos.stop_floor(price)
            if floor is not None:
                trail_stop = max(floor, trail_stop) if pos.side > 0 else min(floor, trail_stop)
            if pos.side * (trail_stop - pos.soft_stop) > 0:
                pos.soft_stop = round(trail_stop, 2)
                pos.breakeven_moved = True
        if pos.side * (price - pos.soft_stop) <= 0:
            reason = "soft-trail" if pos.gain(pos.soft_stop) >= 0 else "soft-stop"
            log(f"[{pos.symbol}] {reason}: {touch} {price:.2f} through {pos.soft_stop:.2f}")
            if await self._soft_sell(pos, pos.shares, reason, session):
                await self._handle_exit(pos.symbol, pos, reason, wait_for_fills=True)
            return
        if armed and not pos.scaled_out and not pos.scale_skipped:
            half = scale_out_qty(pos.shares, BREAKEVEN_FRACTION * r)
            if half:
                await self._soft_sell(pos, half, "soft-take-profit", session)
                pos.scaled_out = pos.shares < pos.initial_shares
            else:
                pos.scale_skipped = True  # rides the trail whole

    @staticmethod
    def _stop_reason(pos: ActivePosition) -> str:
        """Why a position we didn't close ourselves went flat (best guess)."""
        if pos.trailing_placed:
            return "trail"
        return "breakeven-stop" if pos.breakeven_moved else "stop"

    @staticmethod
    def _moved_stop_reason(pos: ActivePosition, exit_price: float) -> str:
        """A "stop" exit whose fill lies more than half the stop distance on the profit side of the
        initial stop: IB moved the stop (an adjustable stop's trigger was crossed between two
        position reads, so the algo never saw it): the ladder's break-even, else IB's trail."""
        if not (pos.adjust_trigger and exit_price > 0 and pos.entry_price > 0):
            return "stop"
        if pos.side * (exit_price - pos.entry_price) <= -0.5 * pos.stop_pct * pos.entry_price:
            return "stop"
        return "breakeven-stop" if pos.adjust_stop else "trail"

    async def _real_fills(self, symbol: str, pos: ActivePosition) -> dict | None:
        """This trade's actual fills from /orders/executions: exit VWAP, gross
        P&L on the shares closed, and every commission (entry + exits). None when
        executions are unavailable or show no exit fills yet."""
        execs = await self.backend.executions()
        if not execs:
            return None
        since = pos.entry_time - timedelta(seconds=5)

        def at(e):
            t = datetime.fromisoformat(e["time"])
            return t if t.tzinfo else t.replace(tzinfo=UTC)

        def ours(e):
            # Our own fills, and untagged ones (a close by hand in TWS / the
            # dashboard). Never another algo's: on 2026-11-27 order flow's
            # SOXX fills were booked as this algo's 3-share exit (+1269.83).
            ref = e.get("orderRef") or ""
            return ref == ORDER_REF or algo_key(ref) is None

        mine = [
            e
            for e in execs
            if e.get("symbol") == symbol and e.get("time") and at(e) >= since and ours(e)
        ]
        exit_side = "SLD" if pos.side > 0 else "BOT"
        exits = []
        left = pos.initial_shares
        for e in sorted((e for e in mine if e.get("side") == exit_side), key=at):
            if left <= 0:
                break  # later fills on this side aren't this trade's exit
            qty = min(float(e["shares"]), left)
            fee = e.get("commission")
            exits.append(
                {
                    **e,
                    "shares": qty,
                    "commission": None if fee is None else fee * qty / float(e["shares"]),
                }
            )
            left -= qty
        sold = sum(e["shares"] for e in exits)
        if sold <= 0:
            return None
        entries = [e for e in mine if e.get("side") != exit_side]
        proceeds = sum(e["shares"] * e["price"] for e in exits)
        last_exit = max(exits, key=at)
        return {
            # The backend sends None for an untagged fill: an order placed in TWS.
            "manual": "orderRef" in last_exit and last_exit["orderRef"] != ORDER_REF,
            "exit_price": proceeds / sold,
            "gross": pos.side * (proceeds - pos.entry_price * sold),
            # Entry fills and the exit fills taken above (pro rata when capped).
            "commission": sum(e.get("commission") or 0.0 for e in [*entries, *exits]),
            "exit_at": max(at(e) for e in exits).astimezone(pos.entry_time.tzinfo),
            "complete": sold >= pos.initial_shares
            and all(e.get("commission") is not None for e in [*entries, *exits]),
        }

    async def _settle(
        self, symbol: str, pos: ActivePosition, wait_for_fills: bool = False
    ) -> tuple[float, float, float | None]:
        """A closed trade's (exit price, net P&L, commission or None if approximate);
        also records its exit time for the journal. ``wait_for_fills``: we just
        closed it, so give the fills a moment rather than booking an estimate."""
        real = await self._real_fills(symbol, pos)
        if wait_for_fills:
            for _ in range(int(FILL_WAIT_SECONDS / FILL_POLL_SECONDS)):
                if real and real["complete"]:
                    break
                await asyncio.sleep(FILL_POLL_SECONDS)
                real = await self._real_fills(symbol, pos)
        if real:
            exit_price, commission = real["exit_price"], real["commission"]
            net = real["gross"] - commission
            pos.exit_at = real["exit_at"]
            pos.manual_exit = real["manual"]
        else:
            # No executions over HTTP (yet): approximate the rest of the
            # position at the last observed price; scale-outs are already booked.
            exit_price = pos.last_market_price or pos.entry_price
            commission = None
            net = pos.booked_pnl + pos.gain(exit_price) * pos.shares
            pos.exit_at = now_ny()
        return exit_price, net, commission

    async def _refine_excursion(self, pos: ActivePosition, exit_price: float) -> None:
        """Widen the tracked high/low using 1-min bars and the exit price. The
        polled /positions/ price only moves on IB's slow portfolio updates, so
        it misses most of a trade's range. Bars overlapping the entry or exit
        minute are skipped: part of their range is from outside the trade. A
        slow or failed request leaves the tracked values plus the exit price.

        Each minute's print range is clipped to its quote envelope (the same
        minute's BID_ASK bar: high = highest ask, low = lowest bid; checked
        against recorded ticks 2026-11-30): a bad or off-exchange print
        beyond any quote made journal R multiples of 20+. A minute without a
        quote bar keeps its print range. Journal only: the position is closed."""
        highs, lows = [pos.high_price, exit_price], [pos.low_price, exit_price]
        held_seconds = (pos.exit_at - pos.entry_time).total_seconds()
        # IB returns nothing for very short durations, and 86400 S is its "S" limit.
        duration = f"{int(min(max(held_seconds + 120, 3600), 86400))} S"
        try:
            bars, quote_bars = await asyncio.wait_for(
                asyncio.gather(
                    self.backend.history(pos.symbol, "1 min", duration, use_rth=False),
                    self.backend.history(pos.symbol, "1 min", duration, use_rth=False, quotes=True),
                ),
                EXCURSION_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            bars, quote_bars = [], []
        envelope = {}
        for qb in quote_bars:
            try:
                envelope[str(qb["date"])] = (float(qb["low"]), float(qb["high"]))
            except KeyError, TypeError, ValueError:
                continue
        for bar in bars:
            try:
                start = datetime.fromisoformat(str(bar["date"]))
                if start.tzinfo is None:
                    start = start.replace(tzinfo=pos.exit_at.tzinfo)
                if pos.entry_time < start and start + timedelta(minutes=1) <= pos.exit_at:
                    high, low = float(bar["high"]), float(bar["low"])
                    lowest_bid, highest_ask = envelope.get(str(bar["date"]), (low, high))
                    if 0 < lowest_bid <= highest_ask:
                        high = min(max(high, lowest_bid), highest_ask)
                        low = max(min(low, highest_ask), lowest_bid)
                    highs.append(high)
                    lows.append(low)
            except KeyError, TypeError, ValueError:
                continue
        pos.high_price, pos.low_price = max(highs), min(lows)

    async def _handle_exit(
        self, symbol: str, pos: ActivePosition, reason: str = "stop", wait_for_fills: bool = False
    ) -> None:
        exit_price, net, commission = await self._settle(symbol, pos, wait_for_fills)
        if pos.manual_exit:
            reason = "manual"
        elif reason == "stop":
            reason = self._moved_stop_reason(pos, exit_price)
        self.daily_pnl += net - pos.booked_pnl
        # Asymmetric cooldown: a stop-out means the regime likely turned (full
        # pause); a winner that trailed out often keeps trending (short pause).
        minutes = WINNER_COOLDOWN_MINUTES if net > 0 or pos.scaled_out else COOLDOWN_MINUTES
        self.cooldowns[symbol] = now_ny() + timedelta(minutes=minutes)
        log(
            f"[{symbol}] exited ~@ {exit_price:.2f} realized={net:+.2f}{_fees_note(commission)} "
            f"({reason}) | dailyPnL={self.daily_pnl:+.2f} | cooldown {minutes}m"
        )

        await self._cancel_exits(pos)  # best-effort cleanup of any still live
        self.active_positions.pop(symbol, None)
        await self._journal(pos, reason, exit_price, net, commission)
        self._save_open_trades()  # journaled: must not be journaled again after a restart

    # --- trades that close while the algo isn't running ---

    def _open_trades_path(self) -> str:
        return os.path.join(run_logger.LOG_DIR, "top_trade_rate.open.json")

    def _save_open_trades(self) -> None:
        trades = {**self._offline_trades, **self.active_positions}
        text = json.dumps(
            {
                symbol: {
                    **{name: getattr(pos, name) for name in OPEN_TRADE_FIELDS},
                    "entry_time": pos.entry_time.isoformat(),
                }
                for symbol, pos in trades.items()
            },
            default=str,
            indent=1,
            sort_keys=True,
        )
        if text == self._saved_open_trades:
            return
        try:
            run_logger.write_atomic(self._open_trades_path(), text)
            self._saved_open_trades = text
        except OSError as e:
            log(f"open trades save failed: {e}")

    def _load_open_trades(self) -> dict[str, ActivePosition]:
        try:
            with open(self._open_trades_path()) as f:
                saved = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log(f"open trades load failed: {e}")
            return {}
        trades = {}
        for symbol, trade in saved.items():
            try:
                trade = {"side": 1, **trade}  # saved before shorts existed
                trades[symbol] = ActivePosition(
                    entry_time=datetime.fromisoformat(trade["entry_time"]),
                    **{name: trade[name] for name in OPEN_TRADE_FIELDS},
                )
            except (KeyError, TypeError, ValueError) as e:
                log(f"[{symbol}] saved trade unreadable, not journaled: {e!r}")
        return trades

    async def _journal_offline_closes(self) -> None:
        """Journal saved trades the broker no longer holds. Daily P&L is left
        alone. Retried each monitor tick if the broker can't be asked: a failed
        read must not look like every position having closed."""
        if not self._offline_trades:
            return
        positions = await self.backend.positions_or_none()
        if positions is None or await self.backend.executions() is None:
            return
        held = {symbol for symbol, p in positions.items() if p.get("position")}
        for symbol, pos in list(self._offline_trades.items()):
            if symbol not in held:
                exit_price, net, commission = await self._settle(symbol, pos)
                log(
                    f"[{symbol}] closed while stopped ~@ {exit_price:.2f} "
                    f"realized={net:+.2f}{_fees_note(commission)}"
                )
                await self._journal(pos, "closed_while_stopped", exit_price, net, commission)
            # Still held: reconciliation adopts it and it's saved from there.
            del self._offline_trades[symbol]
        self._save_open_trades()

    async def _journal(
        self,
        pos: ActivePosition,
        reason: str,
        exit_price: float,
        net: float,
        commission: float | None,
    ) -> None:
        """One CSV row per closed trade: features at entry, outcome in R, and how
        far it went for/against us (MFE/MAE) — the data to tune thresholds on.

        A trade that closed while the algo was stopped and has no exit fill
        (IB keeps only today's) has no known exit time: ``exit_at`` is when the
        restart noticed it, possibly days later. Its bars would measure moves
        after the real exit (11-24: -12.6 / -16.0 / +12.1 R on trades that
        realized -0.1..-0.3 R), so it keeps the excursion tracked while it was
        managed."""
        if not (reason == "closed_while_stopped" and commission is None):
            await self._refine_excursion(pos, exit_price)
        risk = pos.initial_shares * pos.entry_price * pos.stop_pct
        unit = pos.entry_price * pos.stop_pct  # one R per share
        now = pos.exit_at  # with approximate P&L, when the close was noticed
        row = {
            "date": now.date().isoformat(),
            "symbol": pos.symbol,
            "side": "long" if pos.side > 0 else "short",
            "entry_time": pos.entry_time.strftime("%H:%M:%S"),
            "exit_time": now.strftime("%H:%M:%S"),
            "minutes_held": round((now - pos.entry_time).total_seconds() / 60, 1),
            "reason": reason,
            "shares": pos.initial_shares,
            "entry_price": round(pos.entry_price, 4),
            "exit_price": round(exit_price, 4),
            "stop_pct": round(pos.stop_pct * 100, 3),
            "risk_usd": round(risk, 2),
            "net_pnl": round(net, 2),
            "commission": round(commission, 2) if commission is not None else None,
            "pnl_source": "fills" if commission is not None else "approx",
            "r_multiple": round(net / risk, 3) if risk else None,
            "mfe_r": round(pos.gain(pos.best_price) / unit, 3) if unit else None,
            "mae_r": round(pos.gain(pos.worst_price) / unit, 3) if unit else None,
            "scaled_out": pos.scaled_out,
            "trailed": pos.trailing_placed or reason == "soft-trail",
            **{k: (pos.features or {}).get(k) for k in JOURNAL_FEATURES},
        }
        try:
            run_logger.append_journal("top_trade_rate", row)
        except OSError as e:
            log(f"[{pos.symbol}] journal write failed: {e}")

    @order_work
    async def _bank_mini_profit(self, pos: ActivePosition, pnl_pct: float) -> None:
        """Protect the mini profit: close half at the touch (realized, in the bank)
        and ratchet the remainder's stop to breakeven. From here the trade as a
        whole cannot lose — the frequent small winners this algo hunts are
        locked in, while the runner half keeps the upside.

        Cancel-then-place throughout (two live exit orders would over-close).
        If the scale-out can't fill this tick, the stop is re-armed and the
        whole step retries on the next monitor pass."""
        r = pos.entry_price * pos.stop_pct
        sell_shares = scale_out_qty(pos.shares, BREAKEVEN_FRACTION * r)
        keep_shares = pos.shares - sell_shares

        if not await self._cancel_for_replace(pos, pos.hard_stop_id, "stop"):
            return
        pos.hard_stop_id = None

        if sell_shares >= 1 and keep_shares >= 1:
            quote = await self.backend.quote(pos.symbol)
            touch = quote.get("bid" if pos.side > 0 else "ask") if quote else None
            ref = touch or pos.last_market_price or pos.entry_price
            buffer = QUOTE_BUFFER_PCT if touch else LIMIT_SLIPPAGE_PCT
            limit_price = round(ref * (1 - pos.side * buffer), 2)
            result = await self.backend.fill_limit(
                pos.symbol, pos.exit_action, sell_shares, limit_price
            )
            filled = int(result.get("filled") or 0) if result else 0
            if filled > 0:
                fill_price = float(result.get("avgFillPrice") or limit_price)
                banked = pos.gain(fill_price) * filled
                self.daily_pnl += banked
                pos.booked_pnl += banked
                pos.shares -= filled
                pos.scaled_out = True
                log(
                    f"[{pos.symbol}] +{pnl_pct * 100:.2f}% -> banked {filled} @ {fill_price:.2f} "
                    f"({banked:+.2f}) | dailyPnL={self.daily_pnl:+.2f}"
                )
            else:
                # Couldn't bank this tick: re-arm the original stop and retry.
                fallback = pos.stop_level()
                pos.hard_stop_id = await self.backend.place_stop(
                    pos.symbol, pos.shares, fallback, pos.exit_action
                )
                log(f"[{pos.symbol}] scale-out unfilled; re-armed stop @ {fallback:.2f}")
                return

        # Break-even stop (after all costs) under whatever remains; if the
        # price is already back inside the costs, keep the original stop.
        stop_price = pos.breakeven_level()
        if pos.last_market_price and pos.side * (pos.last_market_price - stop_price) <= 0:
            fallback = pos.stop_level()
            pos.hard_stop_id = await self.backend.place_stop(
                pos.symbol, pos.shares, fallback, pos.exit_action
            )
            log(f"[{pos.symbol}] inside the costs; break-even later, stop @ {fallback:.2f}")
            return
        new_id = await self.backend.place_stop(pos.symbol, pos.shares, stop_price, pos.exit_action)
        if new_id is None:
            fallback = pos.stop_level()
            pos.hard_stop_id = await self.backend.place_stop(
                pos.symbol, pos.shares, fallback, pos.exit_action
            )
            log(f"[{pos.symbol}] breakeven ratchet failed; re-armed stop @ {fallback:.2f}")
            return
        pos.hard_stop_id = new_id
        pos.breakeven_moved = True
        log(f"[{pos.symbol}] remainder {pos.shares} stopped at breakeven @ {stop_price:.2f}")

    async def _manage_ladder(self, pos: ActivePosition, pnl_pct: float) -> None:
        """The exit ladder on a broker-stopped RTH position (see EXIT_LADDER): move the stop to
        the level it wants (cancel-then-place, only ever tighter); from +LADDER_TRAIL_AT_R a
        trail, widened in tiers."""
        if pos.trailing_placed:
            await self._maybe_widen_trail(pos, pnl_pct)
            return
        r = pos.entry_price * pos.stop_pct
        if not r:
            return
        if pos.gain(pos.best_price) >= LADDER_TRAIL_AT_R * r:
            if pos.tp_id is not None:  # the trail leaves the stop's OCA group
                await self.backend.cancel(pos.tp_id)
                pos.tp_id, pos.tp_remaining = None, 0
            await self._graduate_to_trailing(
                pos, pos.gain(pos.last_market_price) * pos.shares, pnl_pct
            )
            return
        want = ladder_stop(pos.side, pos.entry_price, r, pos.best_price, pos.breakeven_level())
        have = pos.stop_at or pos.stop_level()
        if want is None or pos.side * (want - have) < 0.01:
            return
        await self._move_stop(pos, want)

    @order_work
    async def _move_stop(self, pos: ActivePosition, level: float) -> None:
        """Replace the broker stop with one at ``level``: only once IB confirmed the old one
        ended unfilled (two live exit-side stops would over-close; one that filled changed the
        position), else nothing moves this pass; put the old level back if the new one fails."""
        if pos.hard_stop_id is not None and not await self._cancel_for_replace(
            pos, pos.hard_stop_id, "ladder stop"
        ):
            return
        pos.hard_stop_id = None
        if pos.tp_id is not None:  # a stop placed alone leaves the take-profit's OCA group
            await self.backend.cancel(pos.tp_id)
            pos.tp_id, pos.tp_remaining = None, 0
        old = pos.stop_at or pos.stop_level()
        new_id = await self.backend.place_stop(pos.symbol, pos.shares, level, pos.exit_action)
        if new_id is None:
            pos.hard_stop_id = await self.backend.place_stop(
                pos.symbol, pos.shares, old, pos.exit_action
            )
            status = "kept" if pos.hard_stop_id is not None else "FAILED to re-arm"
            log(f"[{pos.symbol}] ladder stop @ {level:.2f} failed; {status} stop @ {old:.2f}")
            return
        pos.hard_stop_id = new_id
        pos.stop_at = level
        pos.breakeven_moved = pos.breakeven_moved or pos.side * (level - pos.breakeven_level()) >= 0
        log(f"[{pos.symbol}] ladder: stop {old:.2f} -> {level:.2f} (best {pos.best_price:.2f})")

    @staticmethod
    def _protective_stop_price(pos: ActivePosition) -> float:
        """Hard-stop level for a position: breakeven once ratcheted, else the
        original vol-scaled stop off entry."""
        if pos.stop_at:
            return pos.stop_at
        if pos.breakeven_moved:
            return pos.breakeven_level()
        return pos.stop_level()

    async def _cancel_for_replace(
        self, pos: ActivePosition, order_id: int | None, what: str
    ) -> bool:
        """Cancel an exit order that is about to be replaced; True once IB confirmed it ended
        unfilled. A cancel not yet confirmed keeps the old order (still working: a replacement
        beside it would over-close), and one that filled means the position changed: either
        way nothing is replaced this pass, and the monitor's next positions read decides."""
        outcome = await self.backend.cancel_confirmed(order_id, pos.symbol, pos.side * pos.shares)
        if outcome != "done":
            log(f"[{pos.symbol}] {what} {order_id} cancel {outcome}: not replaced this pass")
        return outcome == "done"

    async def _rearm_hard_stop(self, pos: ActivePosition, reason: str) -> None:
        """Fallback when a trailing stop can't be placed: drop back to a hard
        stop and the un-graduated state, so the position is never left without
        protection and the monitor retries graduation on its next pass."""
        stop_price = self._protective_stop_price(pos)
        pos.hard_stop_id = await self.backend.place_stop(
            pos.symbol, pos.shares, stop_price, pos.exit_action
        )
        pos.trailing_id = None
        pos.trailing_placed = False
        pos.trail_pct = 0.0
        status = "re-armed" if pos.hard_stop_id is not None else "FAILED to re-arm"
        log(f"[{pos.symbol}] {reason}; {status} hard stop @ {stop_price:.2f}")

    @staticmethod
    def _trail_pct_for_profit(pnl_pct: float, stop_pct: float) -> float:
        """Widest trail whose threshold the position has reached. Tiers are in
        stop-width multiples, so quiet and wild symbols scale equivalently;
        the placed width is clamped to sane absolute bounds."""
        r_multiple = pnl_pct / stop_pct if stop_pct else 0.0
        mult = trail_width_mult(r_multiple)
        if EXIT_LADDER and r_multiple < TRAIL_TIERS[2][0]:
            mult *= LADDER_FIRST_W  # the ladder's tighter first trail (broker trails, RTH)
        trail = mult * stop_pct * 100.0  # percent of price
        return round(min(max(trail, TRAIL_MIN_PCT), TRAIL_MAX_PCT), 2)

    @order_work
    async def _graduate_to_trailing(
        self, pos: ActivePosition, unrealized: float, pnl_pct: float
    ) -> None:
        # Cancel hard stop, then place trailing. Brief unprotected window is the
        # simplest safe transition (two live SELL stops would over-sell).
        if not await self._cancel_for_replace(pos, pos.hard_stop_id, "stop"):
            return
        pos.hard_stop_id = None

        trail = self._trail_pct_for_profit(pnl_pct, pos.stop_pct)
        # The trail starts no looser than the stop it replaces (the ladder's lock or the
        # break-even): graduation keys on the best price, and a pass delayed by an unconfirmed
        # cancel, or a retrace since, would otherwise start a % trail off the current price,
        # below the lock. A floor past the price triggers at once, as that stop would have.
        floor = self._protective_stop_price(pos)
        new_id = await self.backend.place_trailing(
            pos.symbol, pos.shares, trail, stop_price=floor, action=pos.exit_action
        )
        if new_id is None:
            # Never leave the position naked: put the hard stop back and stay
            # un-graduated so the next monitor pass retries the graduation.
            await self._rearm_hard_stop(pos, f"trailing {trail}% placement failed")
            return
        pos.trailing_id = new_id
        pos.trailing_placed = True
        pos.trail_pct = trail
        log(f"[{pos.symbol}] +{unrealized:.2f} ({pnl_pct * 100:.2f}%) -> trailing {trail}% placed")

    @order_work
    async def _maybe_widen_trail(self, pos: ActivePosition, pnl_pct: float) -> None:
        """Widen-only dynamic trail: as the position runs into higher profit tiers,
        replace the trailing stop with a wider one so genuine runners get room.
        Never tightens, so it can't shrink the room or lower locked profit on a dip."""
        target = self._trail_pct_for_profit(pnl_pct, pos.stop_pct)
        if target <= pos.trail_pct:
            return
        if pos.tp_id is not None:
            # The standalone replacement trail leaves the OCA group; a
            # still-resting take-profit next to it could over-sell.
            if not await self._cancel_for_replace(pos, pos.tp_id, "take-profit"):
                return
            pos.tp_id, pos.tp_remaining = None, 0
        # Cancel-then-replace (brief unprotected window, same as graduation).
        if not await self._cancel_for_replace(pos, pos.trailing_id, "trail"):
            return
        floor = self._protective_stop_price(pos)  # never below the lock (see graduation)
        new_id = await self.backend.place_trailing(
            pos.symbol, pos.shares, target, stop_price=floor, action=pos.exit_action
        )
        if new_id is None:
            # The old trail is already cancelled: restore it at its previous
            # width, else fall back to a hard stop (re-graduates next pass).
            restored = await self.backend.place_trailing(
                pos.symbol, pos.shares, pos.trail_pct, stop_price=floor, action=pos.exit_action
            )
            if restored is None:
                await self._rearm_hard_stop(pos, f"widen trail to {target}% failed")
                return
            pos.trailing_id = restored
            log(
                f"[{pos.symbol}] widen trail to {target}% failed; restored {pos.trail_pct}% "
                "trail, will retry next tick"
            )
            return
        log(
            f"[{pos.symbol}] +{pnl_pct * 100:.2f}% -> widen trail {pos.trail_pct:.1f}%->{target:.1f}%"
        )
        pos.trailing_id = new_id
        pos.trail_pct = target

    # --- main loops ---

    async def _scan_loop(self) -> None:
        while self._running:
            try:
                self.refresh_guard()
                if market_session(now_ny()) in SESSIONS:
                    self.scan_symbols = await self.fetch_top_trade_rate()
                    await self.refresh_watch(self.scan_symbols)
                else:
                    self._end_session_turns()
            except Exception as e:
                log(f"scan loop error: {e}")
            await asyncio.sleep(POLL_INTERVAL_SECONDS)

    async def _depth_loop(self) -> None:
        while self._running:
            try:
                await self.poll_guarded()
                await self.poll_depth()
            except Exception as e:
                log(f"depth loop error: {e}")
            await asyncio.sleep(DEPTH_POLL_SECONDS)

    async def _monitor_loop(self) -> None:
        while self._running:
            try:
                await self.monitor_positions()
                await self._journal_offline_closes()
                self._save_open_trades()
            except Exception as e:
                log(f"monitor loop error: {e}")
            await asyncio.sleep(MONITOR_INTERVAL_SECONDS)

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        self._flatten_requested = True
        try:
            await self._flatten_all()
        finally:
            self._save_open_trades()

    async def run(self) -> None:
        self._offline_trades = self._load_open_trades()
        await self._journal_offline_closes()
        await self._reconcile_existing_positions()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | sessions={','.join(s for s in ALL_SESSIONS if s in SESSIONS)} "
            f"native_exits={NATIVE_EXITS} "
            f"depth_lines={DEPTH_LINES} flip_exit={FLIP_EXIT} "
            f"rank={'best-ranked per scan' if RANK_DEPTH else 'off'} "
            f"imbalance>={ENTER_IMBALANCE} "
            f"over {IMBALANCE_WINDOW} polls (last>={ENTER_LAST_MIN}) | "
            f"daily_loss_limit={DAILY_LOSS_LIMIT} risk/trade=${RISK_PER_TRADE} "
            f"max_notional=${MAX_NOTIONAL} stop={STOP_VOL_MULT}x30mVol "
            f"breakeven@{BREAKEVEN_FRACTION}xStop scale-out={SCALE_OUT_FRACTION} | "
            f"shorts={'on' if SHORTS else 'off'} short_time_stop={SHORT_TIME_STOP}s"
        )
        # These run independently so a slow scan or entry never starves position
        # monitoring.
        try:
            await asyncio.gather(
                self._scan_loop(),
                self._depth_loop(),
                self._monitor_loop(),
                self._quote_loop(),
                self._shadow_loop(),
            )
        finally:
            self._save_open_trades()


# "pullback" = the rule that runs on paper from 2026-12-31 (utils/pullback.py, pinned in its run_env);
# "book" = the order-book rule above, which the script runs on its own
RULE = os.environ.get("TTR_RULE", "book")


def make_algo() -> TopTradeRateAlgo | PullbackAlgo:
    """The rule that runs (TTR_RULE); the backtester asks here too."""
    algo = TopTradeRateAlgo()
    if RULE != "pullback":
        return algo
    algo.pullback_state = DayState("top_trade_rate")
    return PullbackAlgo(algo, log)


def main() -> None:
    run_algo(make_algo(), log)


if __name__ == "__main__":
    main()
