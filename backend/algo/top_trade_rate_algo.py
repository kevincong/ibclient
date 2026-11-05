"""Top Trade Rate algo.

Polls IBKR's TOP_TRADE_RATE scanner, applies entry filters, opens guarded
long positions, banks a partial profit early, and graduates the remainder to
a trailing stop once it has earned a cushion. Objective: protect mini profits
across frequent trades.

The risk design follows the published "stocks in play" day-trading research
(Zarattini, Barbon & Aziz, SSRN 4729284; and their SPY intraday-momentum
paper, SSRN 4824172):

  * Universe = unusually active stocks. The TOP_TRADE_RATE scanner is this
    paper's "stocks in play" filter — in their tests, restricting to the most
    active names was the difference between a flat equity curve and a strongly
    profitable one.
  * Volatility-scaled brackets, not fixed percentages. Stops, mini-profit
    triggers, and trail widths are multiples of each symbol's own short-term
    volatility (their stops are fractions of ATR; their SPY bands are N-sigma
    noise areas). A fixed 1.5% stop is noise on a wild mover and a cavern on a
    quiet one.
  * Risk-based sizing, not fixed notional: shares = dollar risk / stop
    distance (their 1%-of-capital rule), capped by a notional ceiling.
  * Tight stops on momentum entries are theoretically sound: stop-loss rules
    add value precisely when returns exhibit short-horizon momentum
    (Kaminski & Lo, "When Do Stop-Loss Rules Stop Losses?", JFM 2014).

Exits are broker-managed by default (TTR_NATIVE_EXITS=0 falls back to the
software ladder): the entry bracket's stop is an IB *adjustable stop* that
IB itself converts, at +0.5x stop, into a trailing stop starting at the entry
price and trailing 0.66x stop width behind the high. After the fill a
take-profit limit for half the shares at that same +0.5x joins the stop's
OCA group (reduce-on-fill, type 2), so its fill shrinks the stop to the
runner. (It can't be a bracket child: TWS resizes attached orders to the
parent's quantity.) If TWS reports no OCA group, no take-profit is placed. No
polling delay, no cancel/replace window, and the take-profit rests at the
target instead of selling into the bid. The software still widens the trail
in tiers as a runner goes further and runs the time/end-of-day exits.

Mini-profit protection ladder (per position, all widths = f(stop width)):
  +0.5x stop  ->  SELL half at the bid (bank the mini profit) and ratchet the
                  remainder's stop to breakeven — the trade can no longer lose
  +1.0x stop  ->  graduate the runner to a trailing stop, widened in tiers as
                  it runs

Loss-avoidance guards (from reviewing live runs, where losers clustered in
sub-$5 names, leveraged ETFs, simultaneous entries, and chased re-entries):
  * universe: price >= $5, exchange-listed common stock / ADR only (no ETFs —
    an inverse 3x ETF is an index bet, not a stock in play, so inverse ETFs
    are traded only as the market-direction bet below — and no OTC/pink
    sheets, whose thin books gap through stops)
  * market direction: with SPY and QQQ both below session VWAP and falling,
    the only entries are inverse ETFs (RTH, half risk). TTR_REGIME_GATE=1 also
    requires both above VWAP and rising for any entry.
  * concentration: at most MAX_NEW_PER_SCAN new per scan, one position per
    industry category, and optionally a cap on open positions (TTR_MAX_OPEN)
  * no chasing: an entry that doesn't fill (or a too-wide spread) puts the
    symbol on a back-off; the move already left without us
  * in play, by volume: time-of-day relative volume (today so far vs the
    same time on prior sessions) must be >= MIN_RVOL, and feeds the score —
    the Zarattini/Barbon/Aziz "stocks in play" measure, which a raw trade-rate
    rank (dominated by cheap, always-busy names) only approximates
  * buyers in control: right before entry, the last minute of trades must be
    mostly buyer-initiated (Lee-Ready on IB ticks, Level 1 data only)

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
    stop, half take-profit at +0.5x stop, then a trail from the entry 0.66x
    stop behind the high — the same shape as the broker-managed RTH exits;
  * crossing into/out of RTH swaps broker-held and software-held protection.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP, so it never
competes with the backend/UI for the market-data session.

Run (backend must be up):
    python backend/algo/top_trade_rate_algo.py
"""

import asyncio
import json
import os
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import run_logger
from algo_common import (
    BACKEND_URL,
    BackendClient,
    ema,
    make_logger,
    now_ny,
    order_flags,
    rsi,
    run_algo,
    session_end,
)
from algo_common import session as market_session

# Cadence
POLL_INTERVAL_SECONDS = 60  # scanner refresh
MONITOR_INTERVAL_SECONDS = 5  # P&L / exit monitor
SCORE_CONCURRENCY = 4  # parallel candidate scoring (price + history each)
ENTRY_SETTLE_SECONDS = 15  # grace after a fill before the monitor may treat a position as
# "gone" — the backend's /positions/ can lag a just-filled order

# Entry filters
MIN_PRICE = 5.0  # sub-$5 names: a 1-2% stop sits inside their tick noise
# Contract types allowed (IB ContractDetails.stockType). ETFs/ETNs are out, except
# INVERSE_ETFS in a bearish market: leveraged/inverse products dominate the
# trade-rate scanner and behave like index bets. Unknown type (lookup failed) is
# allowed rather than blocking.
ALLOWED_STOCK_TYPES = {"COMMON", "ADR", "REIT"}
# OTC venues (IB primaryExchange): unsponsored pink-sheet ADRs show up on the
# scanner but trade thin, with wide spreads and gappy stop fills.
EXCLUDED_EXCHANGES = {"PINK", "OTC", "OTCBB", "GREY"}
MIN_SHARES = 1  # 1 share is fine; this only guards against 0 (price > notional)
MAX_PENDING = 99  # FIFO cap on the pending entry queue (oldest evicted)
LIMIT_SLIPPAGE_PCT = 0.005  # fallback limit buffer when no live bid/ask
QUOTE_BUFFER_PCT = 0.001  # buffer past the ask when pricing off the live quote
MAX_SPREAD_PCT = 0.004  # skip entries when spread/mid > 0.4% — the round-trip
# cost would eat most of the mini-profit trigger

# Concentration: simultaneous momentum longs are one correlated bet.
# TTR_MAX_OPEN caps open positions; 0 (the default) means no cap.
MAX_OPEN_POSITIONS = int(os.environ.get("TTR_MAX_OPEN", "0"))
MAX_NEW_PER_SCAN = 2
MAX_PER_CATEGORY = 1  # positions per IB industry category (e.g. Semiconductors)

# Back-offs that stop the algo chasing: an unfilled marketable entry means
# the price ran away; a wide spread rarely tightens within one scan.
UNFILLED_COOLDOWN_MINUTES = 15
SPREAD_COOLDOWN_MINUTES = 5

# Relative volume (GET /market/rvol): gate and score. RVOL_SCALE saturates the
# score (3x a normal day = full marks).
MIN_RVOL = float(os.environ.get("TTR_MIN_RVOL", "1.5"))
RVOL_SCALE = 3.0
# Order-flow confirmation (GET /market/flow) right before entry: over the last
# FLOW_WINDOW_SECONDS, at least MIN_FLOW_TRADES reported trades and a
# buyer-initiated share >= MIN_BUY_RATIO. TTR_FLOW_CONFIRM=0 disables.
FLOW_CONFIRM = os.environ.get("TTR_FLOW_CONFIRM", "1") != "0"
FLOW_WINDOW_SECONDS = 60
MIN_FLOW_TRADES = 20
MIN_BUY_RATIO = 0.55
FLOW_COOLDOWN_MINUTES = 3  # sellers in control now; look again shortly

# Market direction, from these indexes vs their session VWAP and their price
# REGIME_SLOPE_BARS minutes ago. Bearish (all below VWAP and falling): the only
# entries are inverse ETFs, RTH only, one at a time, at reduced risk. They're plain
# longs, so no borrow or short-sale restrictions, and the usual stops and exits
# apply. TTR_INVERSE_ETFS= (empty) disables this. TTR_REGIME_GATE=1 instead pauses
# all entries unless every index is above VWAP and rising (so no inverse ETFs).
REGIME_SYMBOLS = ["SPY", "QQQ"]
REGIME_SLOPE_BARS = 15
REGIME_GATE = os.environ.get("TTR_REGIME_GATE", "0") != "0"
INVERSE_ETFS = [
    s.strip().upper()
    for s in os.environ.get("TTR_INVERSE_ETFS", "SQQQ,SPXU,SOXS").split(",")
    if s.strip()
]
INVERSE_RISK_FACTOR = 0.5

# Trend / momentum signal (computed on 1-min closes).
# IBKR's reqHistoricalData returns nothing for a "600 S" duration, so request a
# reliable window and keep only the most recent TREND_WINDOW_BARS for the signal.
TREND_DURATION = "3600 S"  # 1h request (IBKR-friendly); sliced below
TREND_BAR_SIZE = "1 min"
TREND_WINDOW_BARS = 30  # bars used for the indicators (~30 min of 1-min bars)

EMA_FAST = 9  # fast EMA (~9 min)
EMA_SLOW = 21  # slow EMA (~21 min)
RSI_PERIOD = 14
RSI_MIN = 50.0  # require bullish momentum...
RSI_MAX = 85.0  # ...but skip true blow-off tops
ROC_LOOKBACK = 5  # bars (~5 min) for rate-of-change
ROC_THRESHOLD = 0.002  # >=0.2% move over the lookback to confirm

# Ranking & quality gate — entry requires a genuine uptrend (EMA stack aligned,
# above VWAP, bullish RSI, positive ROC); eligible candidates are then scored and
# entered best-first when the composite clears MIN_SCORE.
ACTIVITY_WEIGHT = 0.3  # scanner trade-rate rank
TREND_WEIGHT = 0.4  # EMA fast/slow separation (trend strength)
MOMENTUM_WEIGHT = 0.3  # rate-of-change strength
EMA_SEP_SCALE = 0.004  # 0.4% fast/slow EMA separation saturates trend score
ROC_SCALE = 0.006  # 0.6% ROC saturates the momentum score
MIN_SCORE = 0.45  # composite quality threshold to enter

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
SCALE_OUT_FRACTION = 0.5  # fraction of the position sold at the mini-profit
TRAIL_TRIGGER_FRACTION = 1.0  # graduate the runner to a trail at 1.0 x stop width
# Dynamic trail tiers, in stop-width multiples: the further the runner goes,
# the wider the (widen-only) trail. Thresholds/widths scale with the position's
# stop width so quiet and wild symbols get equivalent treatment.
TRAIL_TIERS = [
    (1.0, 0.66),  # +1.0x stop: trail 0.66x stop width
    (2.0, 1.00),  # +2.0x stop: trail 1.00x
    (3.3, 1.33),  # +3.3x stop: trail 1.33x
    (5.3, 2.00),  # +5.3x stop: trail 2.00x
    (8.0, 2.66),  # +8.0x stop: trail 2.66x
]
# Broker-managed exits (bracket take-profit + IB adjustable stop); "0" uses
# the software ladder (_bank_mini_profit / _graduate_to_trailing) instead.
NATIVE_EXITS = os.environ.get("TTR_NATIVE_EXITS", "1") != "0"
TRAIL_MIN_PCT = 0.5  # absolute clamp on placed trail width (percent)
TRAIL_MAX_PCT = 4.0

# Sizing — risk-based (the paper's 1%-of-capital rule, expressed in dollars):
# shares = RISK_PER_TRADE / stop distance, capped by MAX_NOTIONAL. Equal risk
# per trade instead of equal notional.
RISK_PER_TRADE = 12.0  # $ lost if the initial stop is hit
MAX_NOTIONAL = 1500.0  # hard notional cap regardless of stop tightness

DAILY_LOSS_LIMIT = -30.0  # halt new entries once today's realized P&L is below this
# Costs: IB charges per order, so a small position can't earn its fees back.
FEE_PER_ORDER = float(os.environ.get("TTR_FEE_PER_ORDER", "1.0"))
# Skip an entry whose round-trip fees (2 orders) exceed this share of its risk.
MAX_FEE_RISK = float(os.environ.get("TTR_MAX_FEE_RISK", "0.4"))
COOLDOWN_MINUTES = 30  # after a losing exit (stop-out: regime likely turned)
WINNER_COOLDOWN_MINUTES = 10  # after a profitable exit — trends that paid once
# often continue; allow earlier re-entry
# Time stop: momentum that hasn't shown up within the window is dead capital —
# it pays opportunity cost all day and tends to get dumped flat (or worse) at
# the EOD flatten anyway. Exits positions still below STALL_FRACTION x stop
# width and not yet graduated to a trailing stop.
STALL_EXIT_MINUTES = 45
STALL_FRACTION = 0.4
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
    "score",
    "activity",
    "trend_score",
    "ema_sep_pct",
    "roc_pct",
    "rsi",
    "vwap_dist_pct",
    "vol30_pct",
    "spread_pct",
    "category",
    "rvol",
    "buy_ratio",
    "flow_trades",
    "session",
]

log = make_logger("top_trade_rate")

# ActivePosition fields saved for trades still open (with entry_time): what the
# journal needs if the trade closes while the algo isn't running.
OPEN_TRADE_FIELDS = (
    "symbol",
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
ORDER_REF = "algo:top_trade_rate"  # BackendClient(owner=...) tags our orders with this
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


def realized_today(execs: list[dict]) -> float:
    """Today's realized P&L (after fees) on the symbols this algo traded,
    including manual closes of them; other algos' fills don't count."""
    now = now_ny()
    mine = {e["symbol"] for e in execs if e.get("orderRef") == ORDER_REF}
    total = 0.0
    for e in execs:
        ref = e.get("orderRef") or ""
        if e["symbol"] not in mine or (ref.startswith("algo:") and ref != ORDER_REF):
            continue
        if (
            e.get("time")
            and datetime.fromisoformat(e["time"]).astimezone(now.tzinfo).date() == now.date()
        ):
            total += e.get("realizedPNL") or 0.0
    return total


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
    breakeven_moved: bool = False  # hard stop already ratcheted to entry price
    scaled_out: bool = False  # mini profit already banked on half the position
    scale_skipped: bool = False  # too small to scale out of: rides the trail whole
    # Journal bookkeeping
    initial_shares: int = 0
    entry_order_id: int | None = None
    category: str | None = None
    high_price: float = 0.0  # best/worst price seen while held (MFE/MAE)
    low_price: float = 0.0
    booked_pnl: float = 0.0  # P&L already added to daily_pnl (scale-outs)
    # Broker-managed exits (see NATIVE_EXITS)
    native: bool = False
    tp_id: int | None = None  # resting half-size take-profit limit
    tp_price: float = 0.0
    tp_remaining: int = 0  # take-profit shares not yet filled
    adjust_trigger: float = 0.0  # price at which IB converts the stop to a trail
    # Software-managed protection (outside RTH): no broker stop is working.
    soft: bool = False
    soft_stop: float = 0.0
    features: dict | None = None  # entry signal snapshot for the journal
    exit_at: datetime | None = None  # last exit fill, set when the trade is settled
    manual_exit: bool = False  # its last exit fill wasn't our order (set when settled)

    def __post_init__(self) -> None:
        self.initial_shares = self.initial_shares or self.shares
        self.high_price = self.high_price or self.entry_price
        self.low_price = self.low_price or self.entry_price


@dataclass
class TrendMetrics:
    passes: bool  # genuine uptrend (EMA aligned & rising, above VWAP, RSI ok, +ROC)
    vwap_dist: float  # fractional distance of last close above VWAP
    momentum: float  # rate-of-change over ROC_LOOKBACK bars
    ema_sep: float  # (ema_fast - ema_slow) / ema_slow — trend strength
    rsi: float  # Wilder RSI of the close series
    vol30: float  # realized 30-min volatility (stdev of 1-min returns x sqrt(30))
    last: float  # latest 1-min close


@dataclass
class Candidate:
    symbol: str
    price: float
    shares: int
    score: float
    activity: float
    trend: float
    stop_pct: float  # vol-scaled stop width used for sizing and brackets
    metrics: TrendMetrics | None = None
    category: str | None = None
    rvol: float | None = None


class TopTradeRateAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="top_trade_rate")
        # Insertion-ordered FIFO set of symbols awaiting an entry; oldest evicted
        # once it grows past MAX_PENDING.
        self.potential_trading_list: OrderedDict[str, None] = OrderedDict()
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

    async def close(self) -> None:
        await self.backend.aclose()

    # --- backend HTTP ---

    async def fetch_top_trade_rate(self, limit: int = 20) -> list[str]:
        data = await self.backend.get("/watchlist/top-trade-rate", params={"limit": limit})
        if not data or not data.get("success"):
            return []
        return list(dict.fromkeys(data["data"].get("symbols", [])))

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

    # --- signal helpers ---

    async def _trend_metrics(self, symbol: str) -> TrendMetrics | None:
        rth = market_session(now_ny()) == "RTH"
        bars = await self.backend.history(symbol, TREND_BAR_SIZE, TREND_DURATION, use_rth=rth)
        bars = bars[-TREND_WINDOW_BARS:]  # most-recent window for the signal
        closes = [b["close"] for b in bars if b.get("close")]
        if len(closes) < EMA_SLOW + 1:
            return None
        total_vol = sum(b["volume"] for b in bars if b.get("volume"))
        if total_vol <= 0:
            return None

        vwap = (
            sum(
                ((b["high"] + b["low"] + b["close"]) / 3.0) * b["volume"]
                for b in bars
                if b.get("volume")
            )
            / total_vol
        )
        last = closes[-1]
        ema_fast = ema(closes, EMA_FAST)
        ema_slow = ema(closes, EMA_SLOW)
        rsi_val = rsi(closes, RSI_PERIOD)
        ref = closes[-1 - ROC_LOOKBACK]
        roc = (last - ref) / ref if ref else 0.0
        vwap_dist = (last - vwap) / vwap if vwap else 0.0
        ema_sep = (ema_fast - ema_slow) / ema_slow if ema_slow else 0.0

        # Realized 30-min volatility: stdev of 1-min returns over the window,
        # scaled by sqrt(30). This is the noise unit the brackets are sized in.
        rets = [closes[i] / closes[i - 1] - 1.0 for i in range(1, len(closes)) if closes[i - 1]]
        mean_ret = sum(rets) / len(rets)
        var = sum((r - mean_ret) ** 2 for r in rets) / len(rets)
        vol30 = (var**0.5) * (30**0.5)

        # Genuine uptrend: EMA stack aligned (fast above slow), price above VWAP,
        # bullish (not blow-off) RSI, and positive short-term rate-of-change. No
        # established-trend requirement, so fresh breakouts still qualify.
        passes = (
            ema_fast > ema_slow
            and last > vwap
            and RSI_MIN <= rsi_val <= RSI_MAX
            and roc >= ROC_THRESHOLD
        )
        return TrendMetrics(
            passes=passes,
            vwap_dist=vwap_dist,
            momentum=roc,
            ema_sep=ema_sep,
            rsi=rsi_val,
            vol30=vol30,
            last=last,
        )

    async def _held_symbols(self) -> set[str]:
        """Symbols with a live broker position (any client), to block re-entry."""
        return {
            sym
            for sym, p in (await self.backend.positions()).items()
            if (p.get("position") or 0) != 0
        }

    async def _contract(self, symbol: str) -> dict | None:
        """Cached /market/contract lookup (stock type, industry category)."""
        if symbol not in self.contract_info:
            info = await self.backend.contract_info(symbol)
            if info is None:
                return None  # don't cache failures; retry next scan
            self.contract_info[symbol] = info
        return self.contract_info[symbol]

    async def _index_direction(self, sym: str) -> tuple[str, str] | None:
        """(direction, note) for one index: "up" above its session VWAP and rising
        over the last REGIME_SLOPE_BARS minutes, "down" below it and falling, else
        "mixed". None without enough bars."""
        now = now_ny()
        rth = market_session(now) == "RTH"
        today = now.date().isoformat()
        bars = await self.backend.history(sym, "1 min", "1 D", use_rth=rth)
        # Session VWAP: today's bars (outside RTH that includes pre/post).
        bars = [
            b
            for b in bars
            if b.get("close") and b.get("volume") and str(b.get("date", "")).startswith(today)
        ]
        if len(bars) <= REGIME_SLOPE_BARS:
            return None
        vol = sum(b["volume"] for b in bars)
        vwap = sum((b["high"] + b["low"] + b["close"]) / 3.0 * b["volume"] for b in bars) / vol
        last, ref = bars[-1]["close"], bars[-1 - REGIME_SLOPE_BARS]["close"]
        above = last > vwap
        note = (
            f"{sym} {last:.2f} {'>' if above else '<='} vwap {vwap:.2f}, "
            f"{(last / ref - 1) * 100:+.2f}%/{REGIME_SLOPE_BARS}m"
        )
        direction = (
            "up" if above and last > ref else "down" if not above and last < ref else "mixed"
        )
        return direction, note

    async def _market_direction(self) -> tuple[str, str]:
        """(direction, note) across REGIME_SYMBOLS: "down" only with every index
        down; "up" when no index with data disagrees, so missing data fails open
        for TTR_REGIME_GATE but never counts as bearish; else "mixed". Stops
        reading once the answer can only be "mixed"."""
        seen, notes = set(), []
        for sym in REGIME_SYMBOLS:
            read = await self._index_direction(sym)
            direction, note = read or ("n/a", f"{sym} n/a")
            seen.add(direction)
            notes.append(note)
            if direction == "mixed" or len(seen - {"n/a"}) > 1:
                break
        note = "; ".join(notes)
        if seen == {"down"}:
            return "down", note
        return ("up" if seen <= {"up", "n/a"} else "mixed"), note

    # --- startup reconciliation ---

    async def _reconcile_existing_positions(self) -> None:
        """Adopt any long positions that already exist at the broker so we don't
        double-buy on restart, and ensure each has a protective stop."""
        positions = await self.backend.owned_positions()
        open_orders = await self.backend.open_orders()

        for symbol, item in positions.items():
            if (item.get("position") or 0) <= 0:  # manage longs only
                continue
            shares = int(item["position"])
            entry = float(item.get("avgCost") or item.get("marketPrice") or 0.0)

            stop = next(
                (
                    o
                    for o in open_orders
                    if o["symbol"] == symbol
                    and o["action"] == "SELL"
                    and o["orderType"] in ("STP", "TRAIL")
                ),
                None,
            )
            is_trail = bool(stop and stop["orderType"] == "TRAIL")
            # A resting SELL limit is a broker take-profit from a previous run:
            # keep the position broker-managed so the software ladder doesn't
            # bank the same half again.
            tp = next(
                (
                    o
                    for o in open_orders
                    if o["symbol"] == symbol and o["action"] == "SELL" and o["orderType"] == "LMT"
                ),
                None,
            )
            pos = ActivePosition(
                symbol=symbol,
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
                adjust_trigger=float(tp.get("limitPrice") or 0.0) if tp else 0.0,
            )

            if stop is None and entry > 0:
                stop_price = round(entry * (1 - HARD_STOP_PCT), 2)
                pos.hard_stop_id = await self.backend.place_stop(symbol, shares, stop_price)
                log(
                    f"[{symbol}] adopted {shares} @ {entry:.2f}; placed missing hard stop @ {stop_price:.2f}"
                )
            else:
                kind = "trailing" if is_trail else "stop"
                log(f"[{symbol}] adopted {shares} @ {entry:.2f}; existing {kind} order")

            self.active_positions[symbol] = pos

    # --- entry flow ---

    def _queue_candidate(self, symbol: str) -> None:
        """Append a symbol to the FIFO pending queue, evicting the oldest once it
        exceeds MAX_PENDING. Existing entries keep their position."""
        if symbol in self.potential_trading_list:
            return
        self.potential_trading_list[symbol] = None
        while len(self.potential_trading_list) > MAX_PENDING:
            self.potential_trading_list.popitem(last=False)  # evict oldest (FIFO)

    async def evaluate_candidates(self, symbols: list[str]) -> None:
        # Scanner returns rows ranked by trade rate (index 0 = most active).
        rank = {s: i for i, s in enumerate(symbols)}
        n = max(len(symbols), 1)
        held = await self._held_symbols()
        log(f"scanner watchlist ({len(symbols)}): {', '.join(symbols) if symbols else '(empty)'}")
        for s in symbols:
            if s not in self.active_positions and s not in held and s not in INVERSE_ETFS:
                self._queue_candidate(s)
        log(
            f"pending entry list ({len(self.potential_trading_list)}): "
            f"{', '.join(sorted(self.potential_trading_list)) or '(none)'} | "
            f"held={', '.join(sorted(held)) or '(none)'} active={len(self.active_positions)}"
        )

        allowed, why = self._entries_allowed()
        if not allowed:
            log(f"entries paused: {why}")
            return
        if not await self.backend.market_data_live():
            log("entries paused: market data not live (competing session?)")
            return
        if not await self._load_daily_pnl():
            log("entries paused: can't read today's fills for the daily loss limit")
            return
        if self.daily_pnl <= DAILY_LOSS_LIMIT:
            log(
                f"entries paused: daily loss limit reached ({self.daily_pnl:+.2f} <= {DAILY_LOSS_LIMIT})"
            )
            return
        direction, market = await self._market_direction()
        slots = MAX_NEW_PER_SCAN
        if MAX_OPEN_POSITIONS > 0:
            slots = min(slots, MAX_OPEN_POSITIONS - len(self.active_positions))
        if slots <= 0:
            log(
                f"entries paused: {len(self.active_positions)} open (max {MAX_OPEN_POSITIONS}) "
                f"| market {direction} ({market})"
            )
            return
        if REGIME_GATE and direction != "up":
            log(f"entries paused: index regime not bullish ({market})")
            return

        if direction == "down" and INVERSE_ETFS:
            if market_session(now_ny()) != "RTH":
                log(f"entries paused: market bearish outside RTH ({market})")
                return
            log(f"market bearish: inverse ETFs only ({market})")
            # One at a time: they're all the same bet on the market.
            holding = any(s in self.active_positions or s in held for s in INVERSE_ETFS)
            eligible = [] if holding else [s for s in INVERSE_ETFS if not self._in_cooldown(s)]
            slots = 1
        else:
            eligible = []
            for symbol in list(self.potential_trading_list):
                if symbol in self.active_positions or symbol in held:
                    self.potential_trading_list.pop(symbol, None)
                    continue
                if not self._in_cooldown(symbol):
                    eligible.append(symbol)

        # Score eligible candidates concurrently (bounded), then enter the best
        # first. Each score is a price snapshot + a history request; done
        # sequentially a 20-symbol scan took the better part of a minute, long
        # enough for the move being scored to be over.
        semaphore = asyncio.Semaphore(SCORE_CONCURRENCY)

        async def bounded_score(symbol: str) -> Candidate | None:
            async with semaphore:
                try:
                    return await self._score_candidate(symbol, rank, n)
                except Exception as e:
                    log(f"[{symbol}] score error: {e}")
                    return None

        results = await asyncio.gather(*(bounded_score(s) for s in eligible))
        scored = [c for c in results if c is not None]

        scored.sort(key=lambda c: c.score, reverse=True)
        if scored:
            top = ", ".join(f"{c.symbol}:{c.score:.2f}" for c in scored[:5])
            log(f"ranked candidates: {top}")

        if not scored:
            return
        # One holdings refresh before entering (not one per candidate — the
        # loop below also tracks its own entries via active_positions).
        held = await self._held_symbols()
        opened = 0
        for cand in scored:
            if opened >= slots:
                break
            if cand.symbol in self.active_positions or cand.symbol in held:
                self.potential_trading_list.pop(cand.symbol, None)
                continue
            held_categories = [p.category for p in self.active_positions.values() if p.category]
            if cand.category and held_categories.count(cand.category) >= MAX_PER_CATEGORY:
                log(f"[{cand.symbol}] skip: already holding a {cand.category} name")
                continue
            features = self._features(cand)
            if FLOW_CONFIRM:
                ok, flow = await self._flow_confirms(cand.symbol)
                if not ok:
                    continue
                if flow:
                    features |= {
                        "buy_ratio": flow.get("buy_ratio"),
                        "flow_trades": flow.get("trades"),
                    }
            if await self._open_position(
                cand.symbol,
                cand.shares,
                cand.price,
                cand.stop_pct,
                features=features,
                category=cand.category,
            ):
                opened += 1
            self.potential_trading_list.pop(cand.symbol, None)

    async def _flow_confirms(self, symbol: str) -> tuple[bool, dict | None]:
        """Are buyers initiating the trades right now? Thin flow means the
        name isn't actually in play this minute; mostly seller-initiated flow
        means the uptrend on the 1-min bars is being sold into. Missing data
        fails open, like the regime gate."""
        flow = await self.backend.flow(symbol, FLOW_WINDOW_SECONDS)
        if flow is None:
            log(f"[{symbol}] order flow unavailable; entering without confirmation")
            return True, None
        trades, ratio = flow.get("trades") or 0, flow.get("buy_ratio")
        if trades < MIN_FLOW_TRADES:
            log(f"[{symbol}] skip: only {trades} trades in {FLOW_WINDOW_SECONDS}s (thin tape)")
            self._back_off(symbol, FLOW_COOLDOWN_MINUTES)
            return False, flow
        if ratio is None or ratio < MIN_BUY_RATIO:
            shown = f"{ratio:.0%}" if ratio is not None else "n/a"
            log(
                f"[{symbol}] skip: buyers {shown} of {trades} trades < {MIN_BUY_RATIO:.0%} (sellers in control)"
            )
            self._back_off(symbol, FLOW_COOLDOWN_MINUTES)
            return False, flow
        log(
            f"[{symbol}] order flow ok: buyers {ratio:.0%} of {trades} trades / {flow.get('span_s')}s"
        )
        return True, flow

    @staticmethod
    def _features(cand: Candidate) -> dict:
        m = cand.metrics
        return {
            "score": round(cand.score, 3),
            "activity": round(cand.activity, 3),
            "trend_score": round(cand.trend, 3),
            "ema_sep_pct": round(m.ema_sep * 100, 3) if m else None,
            "roc_pct": round(m.momentum * 100, 3) if m else None,
            "rsi": round(m.rsi, 1) if m else None,
            "vwap_dist_pct": round(m.vwap_dist * 100, 3) if m else None,
            "vol30_pct": round(m.vol30 * 100, 3) if m else None,
            "category": cand.category,
            "rvol": cand.rvol,
        }

    async def _score_candidate(self, symbol: str, rank: dict[str, int], n: int) -> Candidate | None:
        """Price/size/trend filter a symbol and, if it clears the quality gate,
        return a scored Candidate. Returns None to skip (and drops from the
        potential list only on hard disqualifiers like price/size)."""
        # Type check first: cached per symbol, so re-scanned ETFs cost nothing.
        info = await self._contract(symbol)
        stock_type = (info or {}).get("stockType")
        venue = (info or {}).get("primaryExchange")
        inverse = symbol in INVERSE_ETFS
        if not inverse and (
            (stock_type and stock_type not in ALLOWED_STOCK_TYPES) or venue in EXCLUDED_EXCHANGES
        ):
            log(f"[{symbol}] drop: {stock_type} on {venue} ({(info or {}).get('longName')})")
            self.potential_trading_list.pop(symbol, None)
            return None

        # Price from the bars, not a quote: every queued symbol is scored each scan,
        # and quotes would hold that many of IB's ~100 market-data lines. The entry
        # still prices its order off a live quote.
        trend = await self._trend_metrics(symbol)
        if trend is None:
            log(f"[{symbol}] skip: not enough bars for signal")
            return None
        price = trend.last
        if price < MIN_PRICE:
            log(f"[{symbol}] drop: price {price:.2f} < MIN_PRICE {MIN_PRICE}")
            self.potential_trading_list.pop(symbol, None)
            return None

        # Vol-scaled stop width, then risk-based sizing: equal dollar risk per
        # trade (RISK_PER_TRADE / stop distance), capped by MAX_NOTIONAL.
        stop_pct = min(max(STOP_VOL_MULT * trend.vol30, MIN_STOP_PCT), MAX_STOP_PCT)
        risk = RISK_PER_TRADE * (1.0 if market_session(now_ny()) == "RTH" else EXT_RISK_FACTOR)
        risk *= INVERSE_RISK_FACTOR if inverse else 1.0
        shares = int(risk / (price * stop_pct))
        shares = min(shares, int(MAX_NOTIONAL // price))
        if shares < MIN_SHARES:
            log(f"[{symbol}] drop: {shares} shares < MIN_SHARES {MIN_SHARES} @ {price:.2f}")
            self.potential_trading_list.pop(symbol, None)
            return None
        if not trend.passes:
            log(
                f"[{symbol}] skip: no uptrend "
                f"(ema_sep={trend.ema_sep * 100:.2f}% rsi={trend.rsi:.0f} "
                f"roc={trend.momentum * 100:.2f}% vwap_dist={trend.vwap_dist * 100:.2f}%)"
            )
            return None  # leave on list — trend may form on a later poll
        fees = 2 * FEE_PER_ORDER
        trade_risk = shares * price * stop_pct
        if fees > MAX_FEE_RISK * trade_risk:
            log(
                f"[{symbol}] skip: ${fees:.2f} round-trip fees > {MAX_FEE_RISK:.0%} "
                f"of ${trade_risk:.2f} risk"
            )
            return None  # leave on list — a wider or tighter stop may change the size

        rvol = await self.backend.rvol(symbol, use_rth=market_session(now_ny()) == "RTH")
        if rvol is not None and rvol < MIN_RVOL:
            log(f"[{symbol}] skip: relative volume {rvol:.2f}x < {MIN_RVOL}x (not in play)")
            return None  # leave on list — volume may pick up

        # Composite score in [0, 1]: activity (scanner rank blended with
        # relative volume) + trend strength + momentum.
        rank_score = 1.0 - rank.get(symbol, n) / n
        if rvol is None:
            activity = rank_score
        else:
            rvol_score = min(max((rvol - 1.0) / (RVOL_SCALE - 1.0), 0.0), 1.0)
            activity = 0.5 * rank_score + 0.5 * rvol_score
        trend_score = min(max(trend.ema_sep / EMA_SEP_SCALE, 0.0), 1.0)
        mom_score = min(max(trend.momentum / ROC_SCALE, 0.0), 1.0)
        score = (
            ACTIVITY_WEIGHT * activity + TREND_WEIGHT * trend_score + MOMENTUM_WEIGHT * mom_score
        )
        if score < MIN_SCORE:
            log(f"[{symbol}] skip: score {score:.2f} < MIN_SCORE {MIN_SCORE}")
            return None

        return Candidate(
            symbol=symbol,
            price=price,
            shares=shares,
            score=score,
            activity=activity,
            trend=trend_score,
            stop_pct=stop_pct,
            metrics=trend,
            category=(info or {}).get("category"),
            rvol=rvol,
        )

    @staticmethod
    def _native_exits(
        shares: int, limit_price: float, stop_price: float
    ) -> tuple[dict | None, float, int, float]:
        """Bracket fields for broker-managed exits, priced off the entry limit
        (the worst-case fill): take profit on half at +BREAKEVEN_FRACTION R,
        and at that same price IB turns the stop into a trail that starts at
        the entry and trails TRAIL_TIERS[0] R behind the high. Returns
        (exits | None, take-profit price, take-profit shares, trigger)."""
        if not NATIVE_EXITS:
            return None, 0.0, 0, 0.0
        r = limit_price - stop_price
        trigger = round(limit_price + BREAKEVEN_FRACTION * r, 2)
        trail = max(0.01, round(TRAIL_TIERS[0][1] * r, 2))
        if trigger <= limit_price:  # sub-tick R: nothing sensible to adjust
            return None, 0.0, 0, 0.0
        exits = {
            "oca_type": 2,  # a take-profit fill shrinks the stop instead of cancelling it
            "stop_adjust_trigger_price": trigger,
            "stop_adjust_stop_price": limit_price,
            "stop_adjust_trailing_amount": trail,
        }
        # A position too small to scale out of just rides the adjustable stop.
        tp_qty = scale_out_qty(shares, trigger - limit_price)
        return exits, trigger, tp_qty, trigger

    async def _place_take_profit(
        self, symbol: str, qty: int, price: float, oca_group: str | None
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
            symbol, "SELL", qty, price, wait_fill=False, oca_group=oca_group, oca_type=2
        )
        order_id = (result or {}).get("orderId")
        if order_id is None:
            log(f"[{symbol}] take-profit placement failed; riding the stop")
        return order_id

    def _back_off(self, symbol: str, minutes: int) -> None:
        self.cooldowns[symbol] = max(
            self.cooldowns.get(symbol, now_ny()), now_ny() + timedelta(minutes=minutes)
        )

    async def _open_position(
        self,
        symbol: str,
        shares: int,
        ref_price: float,
        stop_pct: float = HARD_STOP_PCT,
        features: dict | None = None,
        category: str | None = None,
    ) -> bool:
        """Bracket entry; True when a position was opened."""
        session = market_session(now_ny())
        if session != "RTH":
            return await self._open_soft(
                symbol, shares, ref_price, stop_pct, session, features, category
            )
        # Price the entry off the live ask (crossing the touch fills
        # deterministically); fall back to last-price + slippage buffer. A book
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
        ask = quote.get("ask") if quote else None
        if ask:
            limit_price = round(ask * (1 + QUOTE_BUFFER_PCT), 2)
        else:
            limit_price = round(ref_price * (1 + LIMIT_SLIPPAGE_PCT), 2)
        # The stop is attached to the entry (one bracket), so it has to be set
        # before the fill: price it off the limit, the worst-case fill. A
        # marketable buy fills at or below it, so the stop is never looser
        # than the vol-scaled width (at most QUOTE_BUFFER_PCT tighter).
        stop_price = round(limit_price * (1 - stop_pct), 2)
        exits, tp_price, tp_qty, trigger = self._native_exits(shares, limit_price, stop_price)
        log(f"[{symbol}] BUY {shares} marketable-limit @ {limit_price:.2f} (ref {ref_price:.2f})")
        result = await self.backend.buy_with_stop(
            symbol, shares, limit_price, stop_price, exits=exits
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
            await self._place_take_profit(symbol, tp_qty, tp_price, result.get("stopOcaGroup"))
            if native
            else None
        )
        tp_qty = tp_qty if tp_id is not None else 0
        log(
            f"[{symbol}] filled {filled} @ {fill_price:.2f} | "
            f"vol-scaled stop @ {stop_price:.2f} ({stop_pct * 100:.2f}%)"
            + (
                f" | broker exits: take {tp_qty} @ {tp_price:.2f}, stop -> trail from "
                f"{limit_price:.2f} at {trigger:.2f}"
                if native
                else ""
            )
        )

        self.active_positions[symbol] = ActivePosition(
            symbol=symbol,
            shares=filled,
            entry_price=fill_price,
            entry_time=now_ny(),
            stop_pct=stop_pct,
            last_market_price=fill_price,
            hard_stop_id=hard_stop_id,
            entry_order_id=result.get("orderId"),
            category=category,
            native=native,
            tp_id=tp_id,
            tp_price=tp_price if native else 0.0,
            tp_remaining=tp_qty,
            adjust_trigger=trigger if native else 0.0,
            features={**(features or {}), "spread_pct": round(spread * 100, 3) if spread else None},
        )
        return True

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
            f"{soft_stop:.2f} ({stop_pct * 100:.2f}%), take half / trail from entry at "
            f"{fill_price * (1 + BREAKEVEN_FRACTION * stop_pct):.2f}"
        )
        self.active_positions[symbol] = ActivePosition(
            symbol=symbol,
            shares=filled,
            entry_price=fill_price,
            entry_time=now_ny(),
            stop_pct=stop_pct,
            last_market_price=fill_price,
            entry_order_id=result.get("orderId"),
            category=category,
            soft=True,
            soft_stop=soft_stop,
            features={
                **(features or {}),
                "spread_pct": round(spread * 100, 3),
                "session": session,
            },
        )
        return True

    # --- position monitoring ---

    async def _flatten_all(self) -> None:
        """End-of-day liquidation of *this algo's* positions only: cancel our
        protective stops then close each symbol we hold. Never uses close-all,
        which would also liquidate other algos' holdings (and orphan their
        stops). Idempotent — re-checks the broker each tick until flat."""
        positions = await self.backend.positions_or_none()
        if positions is None:
            return  # unknown isn't flat: try again next tick
        for symbol, pos in list(self.active_positions.items()):
            if (positions.get(symbol, {}).get("position") or 0) == 0:
                # Already flat (stop fired / closed elsewhere); reconcile.
                await self._handle_exit(symbol, pos, self._stop_reason(pos))
                continue

            # Cancel our protective stops first so the closing order doesn't
            # collide with a live SELL stop (which would oversell).
            await self.backend.cancel(pos.tp_id)
            await self.backend.cancel(pos.hard_stop_id)
            await self.backend.cancel(pos.trailing_id)
            pos.hard_stop_id = None
            pos.trailing_id = None
            pos.tp_id = None

            session = market_session(now_ny())
            reason = "flatten" if self._flatten_requested else None
            log(
                f"[{symbol}] {reason or 'session-end'} flatten ({session}): "
                f"closing {pos.shares} share(s)"
            )
            if session != "RTH":
                # Market orders aren't accepted outside RTH: sell at the bid and
                # keep what doesn't fill (retried next tick) — never abandon it.
                pos.soft = True
                if await self._soft_sell(pos, pos.shares, "session-end", session):
                    await self._handle_exit(
                        symbol, pos, reason or "session-end", wait_for_fills=True
                    )
                continue
            if not await self.backend.close_symbol(symbol):
                log(f"[{symbol}] end-of-day close failed; will retry next tick")
                continue
            await self._handle_exit(symbol, pos, reason or "eod", wait_for_fills=True)

    async def monitor_positions(self) -> None:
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
                await self._manage_soft(pos, session, int(port.get("position") or 0))
                continue
            if pos.soft:
                await self._harden(pos)

            # P&L from our recorded entry, not IBKR's blended avg cost.
            unrealized = (market_price - pos.entry_price) * pos.shares
            entry_notional = pos.entry_price * pos.shares
            if entry_notional <= 0:
                continue
            pnl_pct = unrealized / entry_notional

            if pos.native:
                await self._manage_native(pos, int(port.get("position") or 0), pnl_pct)
                continue

            # All brackets are multiples of this position's vol-scaled stop width.
            if not pos.trailing_placed:
                if pnl_pct >= TRAIL_TRIGGER_FRACTION * pos.stop_pct:
                    await self._graduate_to_trailing(pos, unrealized, pnl_pct)
                elif pnl_pct >= BREAKEVEN_FRACTION * pos.stop_pct and not pos.breakeven_moved:
                    await self._bank_mini_profit(pos, pnl_pct)
                elif await self._is_stalled(pos, pnl_pct):
                    await self._exit_stalled(symbol, pos, pnl_pct)
            else:
                # Already trailing: widen the trail as the winner runs further.
                await self._maybe_widen_trail(pos, pnl_pct)

    async def _manage_native(self, pos: ActivePosition, broker_qty: int, pnl_pct: float) -> None:
        """Bookkeeping around broker-managed exits; IB does the selling.

        - Take-profit fills show up as the broker position shrinking.
        - Once price has reached the trigger, IB has converted the stop into
          a trail: from then on the software only widens it in tiers.
        - Before that, the stall time-stop still applies.
        """
        if 0 < broker_qty < pos.shares:
            sold = pos.shares - broker_qty
            banked = (pos.tp_price - pos.entry_price) * sold
            self.daily_pnl += banked
            pos.booked_pnl += banked
            pos.shares = broker_qty
            pos.scaled_out = True
            pos.tp_remaining = max(0, pos.tp_remaining - sold)
            if pos.tp_remaining == 0:
                pos.tp_id = None  # filled: nothing left to cancel
            log(
                f"[{pos.symbol}] broker take-profit: banked {sold} @ ~{pos.tp_price:.2f} "
                f"({banked:+.2f}) | {pos.shares} riding | dailyPnL={self.daily_pnl:+.2f}"
            )

        if not pos.trailing_placed and pos.high_price >= pos.adjust_trigger:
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
        elif await self._is_stalled(pos, pnl_pct):
            await self._exit_stalled(pos.symbol, pos, pnl_pct)

    # --- software-managed protection (outside RTH) ---

    def _current_protection(self, pos: ActivePosition) -> float:
        """The stop level a position is protected at right now (for handing
        it between broker-held and software-held protection)."""
        if pos.soft:
            return pos.soft_stop
        if pos.trailing_placed:
            trail = pos.trail_pct / 100 if pos.trail_pct else TRAIL_TIERS[0][1] * pos.stop_pct
            return round(max(pos.entry_price, pos.high_price * (1 - trail)), 2)
        return self._protective_stop_price(pos)

    async def _soften(self, pos: ActivePosition, session: str) -> None:
        """RTH -> extended/overnight: broker stops won't work, so cancel every
        broker exit order and protect the position in software at the same
        level."""
        level = self._current_protection(pos)
        for order_id in (pos.tp_id, pos.hard_stop_id, pos.trailing_id):
            await self.backend.cancel(order_id)
        pos.tp_id = pos.hard_stop_id = pos.trailing_id = None
        pos.tp_remaining = 0
        pos.native = pos.trailing_placed = False
        pos.soft, pos.soft_stop = True, level
        log(f"[{pos.symbol}] {session}: broker exits cancelled; software stop @ {level:.2f}")

    async def _harden(self, pos: ActivePosition) -> None:
        """Extended/overnight -> RTH: put a real broker stop back at the
        software level; the software ladder (broker orders) takes over."""
        level = pos.soft_stop
        stop_id = await self.backend.place_stop(pos.symbol, pos.shares, level)
        if stop_id is None:
            log(f"[{pos.symbol}] RTH: broker stop @ {level:.2f} failed; staying software-managed")
            return
        pos.hard_stop_id = stop_id
        pos.soft = False
        pos.breakeven_moved = level >= pos.entry_price
        log(f"[{pos.symbol}] RTH: broker stop @ {level:.2f} replaces the software stop")

    async def _soft_sell(self, pos: ActivePosition, qty: int, reason: str, session: str) -> bool:
        """Sell ``qty`` at a bid-crossing limit routed for ``session``. Returns
        True when the whole position is gone; partial fills shrink it."""
        quote = await self.backend.quote(pos.symbol)
        bid = (quote or {}).get("bid") or (quote or {}).get("last") or pos.last_market_price
        if not bid:
            log(f"[{pos.symbol}] {reason}: no price to sell at; retrying next tick")
            return False
        limit = round(bid * (1 - QUOTE_BUFFER_PCT), 2)
        result = await self.backend.fill_limit(
            pos.symbol, "SELL", qty, limit, **order_flags(session)
        )
        filled = int((result or {}).get("filled") or 0)
        if filled <= 0:
            log(f"[{pos.symbol}] {reason}: sell {qty} @ {limit:.2f} unfilled; retrying next tick")
            return False
        price = float(result.get("avgFillPrice") or limit)
        if filled < pos.shares:
            banked = (price - pos.entry_price) * filled
            self.daily_pnl += banked
            pos.booked_pnl += banked
            pos.shares -= filled
            log(
                f"[{pos.symbol}] {reason}: sold {filled} @ {price:.2f} ({banked:+.2f}); {pos.shares} left"
            )
            return False
        pos.last_market_price = price
        return True

    async def _manage_soft(self, pos: ActivePosition, session: str, broker_qty: int) -> None:
        """Software protection off the live bid, mirroring the RTH broker
        exits: stop; at +0.5x stop sell half and trail from the entry 0.66x
        stop (widening in tiers) behind the high; stall time-stop."""
        if 0 < broker_qty < pos.shares:
            pos.shares = broker_qty  # sold elsewhere (e.g. a fill that raced us)
        quote = await self.backend.quote(pos.symbol)
        if quote and quote.get("live") is False:
            return  # stale price: hold the last trusted stop level, act on nothing
        bid = (quote or {}).get("bid") or pos.last_market_price
        if not bid:
            return
        r = pos.entry_price * pos.stop_pct  # one R per share
        pos.high_price = max(pos.high_price, bid)
        pos.low_price = min(pos.low_price, bid)
        armed = pos.high_price >= pos.entry_price + BREAKEVEN_FRACTION * r
        if armed:
            width_mult = TRAIL_TIERS[0][1]
            for threshold, mult in TRAIL_TIERS:
                if (pos.high_price - pos.entry_price) / r >= threshold:
                    width_mult = mult
            trail_stop = max(pos.entry_price, pos.high_price - width_mult * r)
            if trail_stop > pos.soft_stop:
                pos.soft_stop = round(trail_stop, 2)
                pos.breakeven_moved = True
        if bid <= pos.soft_stop:
            reason = "soft-trail" if pos.soft_stop >= pos.entry_price else "soft-stop"
            log(f"[{pos.symbol}] {reason}: bid {bid:.2f} <= {pos.soft_stop:.2f}")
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
            return
        pnl_pct = (bid - pos.entry_price) / pos.entry_price
        if not armed and await self._is_stalled(pos, pnl_pct):
            log(
                f"[{pos.symbol}] stall exit ({session}): {STALL_EXIT_MINUTES}m at {pnl_pct * 100:+.2f}%"
            )
            if await self._soft_sell(pos, pos.shares, "stall", session):
                await self._handle_exit(pos.symbol, pos, "stall", wait_for_fills=True)

    @staticmethod
    def _stop_reason(pos: ActivePosition) -> str:
        """Why a position we didn't close ourselves went flat (best guess)."""
        if pos.trailing_placed:
            return "trail"
        return "breakeven-stop" if pos.breakeven_moved else "stop"

    async def _real_fills(self, symbol: str, pos: ActivePosition) -> dict | None:
        """This trade's actual fills from /orders/executions: exit VWAP, gross
        P&L on the shares sold, and every commission (entry + exits). None when
        executions are unavailable or show no sells yet."""
        execs = await self.backend.executions()
        if not execs:
            return None
        since = pos.entry_time - timedelta(seconds=5)

        def at(e):
            t = datetime.fromisoformat(e["time"])
            return t if t.tzinfo else t.replace(tzinfo=UTC)

        mine = [e for e in execs if e.get("symbol") == symbol and e.get("time") and at(e) >= since]
        sells = [e for e in mine if e.get("side") == "SLD"]
        sold = sum(e["shares"] for e in sells)
        if sold <= 0:
            return None
        proceeds = sum(e["shares"] * e["price"] for e in sells)
        last_sell = max(sells, key=at)
        return {
            # The backend sends None for an untagged fill: an order placed in TWS.
            "manual": "orderRef" in last_sell and last_sell["orderRef"] != ORDER_REF,
            "exit_price": proceeds / sold,
            "gross": proceeds - pos.entry_price * sold,
            "commission": sum(e.get("commission") or 0.0 for e in mine),
            "exit_at": max(at(e) for e in sells).astimezone(pos.entry_time.tzinfo),
            "complete": sold >= pos.initial_shares
            and all(e.get("commission") is not None for e in mine),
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
            net = pos.booked_pnl + (exit_price - pos.entry_price) * pos.shares
            pos.exit_at = now_ny()
        return exit_price, net, commission

    async def _refine_excursion(self, pos: ActivePosition, exit_price: float) -> None:
        """Widen the tracked high/low using 1-min bars and the exit price. The
        polled /positions/ price only moves on IB's slow portfolio updates, so
        it misses most of a trade's range. Bars overlapping the entry or exit
        minute are skipped: part of their range is from outside the trade. A
        slow or failed request leaves the tracked values plus the exit price."""
        highs, lows = [pos.high_price, exit_price], [pos.low_price, exit_price]
        held_seconds = (pos.exit_at - pos.entry_time).total_seconds()
        # IB returns nothing for very short durations, and 86400 S is its "S" limit.
        duration = f"{int(min(max(held_seconds + 120, 3600), 86400))} S"
        try:
            bars = await asyncio.wait_for(
                self.backend.history(pos.symbol, "1 min", duration, use_rth=False),
                EXCURSION_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            bars = []
        for bar in bars:
            try:
                start = datetime.fromisoformat(str(bar["date"]))
                if start.tzinfo is None:
                    start = start.replace(tzinfo=pos.exit_at.tzinfo)
                if pos.entry_time < start and start + timedelta(minutes=1) <= pos.exit_at:
                    highs.append(float(bar["high"]))
                    lows.append(float(bar["low"]))
            except KeyError, TypeError, ValueError:
                continue
        pos.high_price, pos.low_price = max(highs), min(lows)

    async def _handle_exit(
        self, symbol: str, pos: ActivePosition, reason: str = "stop", wait_for_fills: bool = False
    ) -> None:
        exit_price, net, commission = await self._settle(symbol, pos, wait_for_fills)
        if pos.manual_exit:
            reason = "manual"
        self.daily_pnl += net - pos.booked_pnl
        # Asymmetric cooldown: a stop-out means the regime likely turned (full
        # pause); a winner that trailed out often keeps trending (short pause).
        minutes = WINNER_COOLDOWN_MINUTES if net > 0 or pos.scaled_out else COOLDOWN_MINUTES
        self.cooldowns[symbol] = now_ny() + timedelta(minutes=minutes)
        log(
            f"[{symbol}] exited ~@ {exit_price:.2f} realized={net:+.2f}{_fees_note(commission)} "
            f"({reason}) | dailyPnL={self.daily_pnl:+.2f} | cooldown {minutes}m"
        )

        # Best-effort cleanup of any still-live exit orders.
        await self.backend.cancel(pos.tp_id)
        await self.backend.cancel(pos.hard_stop_id)
        await self.backend.cancel(pos.trailing_id)
        self.potential_trading_list.pop(symbol, None)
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
                    **{field: getattr(pos, field) for field in OPEN_TRADE_FIELDS},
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
                trades[symbol] = ActivePosition(
                    entry_time=datetime.fromisoformat(trade["entry_time"]),
                    **{field: trade[field] for field in OPEN_TRADE_FIELDS},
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
        far it went for/against us (MFE/MAE) — the data to tune thresholds on."""
        await self._refine_excursion(pos, exit_price)
        risk = pos.initial_shares * pos.entry_price * pos.stop_pct
        unit = pos.entry_price * pos.stop_pct  # one R per share
        now = pos.exit_at  # with approximate P&L, when the close was noticed
        row = {
            "date": now.date().isoformat(),
            "symbol": pos.symbol,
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
            "mfe_r": round((pos.high_price - pos.entry_price) / unit, 3) if unit else None,
            "mae_r": round((pos.low_price - pos.entry_price) / unit, 3) if unit else None,
            "scaled_out": pos.scaled_out,
            "trailed": pos.trailing_placed or reason == "soft-trail",
            **{k: (pos.features or {}).get(k) for k in JOURNAL_FEATURES},
        }
        try:
            run_logger.append_journal("top_trade_rate", row)
        except OSError as e:
            log(f"[{pos.symbol}] journal write failed: {e}")

    async def _bank_mini_profit(self, pos: ActivePosition, pnl_pct: float) -> None:
        """Protect the mini profit: SELL half at the bid (realized, in the bank)
        and ratchet the remainder's stop to breakeven. From here the trade as a
        whole cannot lose — the frequent small winners this algo hunts are
        locked in, while the runner half keeps the upside.

        Cancel-then-place throughout (two live SELL orders would over-sell).
        If the scale-out can't fill this tick, the stop is re-armed and the
        whole step retries on the next monitor pass."""
        r = pos.entry_price * pos.stop_pct
        sell_shares = scale_out_qty(pos.shares, BREAKEVEN_FRACTION * r)
        keep_shares = pos.shares - sell_shares

        await self.backend.cancel(pos.hard_stop_id)
        pos.hard_stop_id = None

        if sell_shares >= 1 and keep_shares >= 1:
            quote = await self.backend.quote(pos.symbol)
            bid = quote.get("bid") if quote else None
            ref = bid or pos.last_market_price or pos.entry_price
            limit_price = round(ref * (1 - (QUOTE_BUFFER_PCT if bid else LIMIT_SLIPPAGE_PCT)), 2)
            result = await self.backend.fill_limit(pos.symbol, "SELL", sell_shares, limit_price)
            filled = int(result.get("filled") or 0) if result else 0
            if filled > 0:
                fill_price = float(result.get("avgFillPrice") or limit_price)
                banked = (fill_price - pos.entry_price) * filled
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
                fallback = round(pos.entry_price * (1 - pos.stop_pct), 2)
                pos.hard_stop_id = await self.backend.place_stop(pos.symbol, pos.shares, fallback)
                log(f"[{pos.symbol}] scale-out unfilled; re-armed stop @ {fallback:.2f}")
                return

        # Breakeven stop under whatever remains.
        stop_price = round(pos.entry_price, 2)
        new_id = await self.backend.place_stop(pos.symbol, pos.shares, stop_price)
        if new_id is None:
            fallback = round(pos.entry_price * (1 - pos.stop_pct), 2)
            pos.hard_stop_id = await self.backend.place_stop(pos.symbol, pos.shares, fallback)
            log(f"[{pos.symbol}] breakeven ratchet failed; re-armed stop @ {fallback:.2f}")
            return
        pos.hard_stop_id = new_id
        pos.breakeven_moved = True
        log(f"[{pos.symbol}] remainder {pos.shares} stopped at breakeven @ {stop_price:.2f}")

    async def _is_stalled(self, pos: ActivePosition, pnl_pct: float) -> bool:
        age_min = (now_ny() - pos.entry_time).total_seconds() / 60.0
        return age_min >= STALL_EXIT_MINUTES and pnl_pct < STALL_FRACTION * pos.stop_pct

    async def _exit_stalled(self, symbol: str, pos: ActivePosition, pnl_pct: float) -> None:
        """Time stop: the momentum thesis expired without paying. Cancel our
        protective stop first (so the closing order can't collide with a live
        SELL stop and oversell), then flatten via the backend."""
        log(f"[{symbol}] stall exit: {STALL_EXIT_MINUTES}m old at {pnl_pct * 100:+.2f}%")
        await self.backend.cancel(pos.tp_id)
        await self.backend.cancel(pos.hard_stop_id)
        pos.hard_stop_id, pos.tp_id, pos.tp_remaining = None, None, 0
        pos.native = False  # broker exits are gone; software manages what's left
        if not await self.backend.close_symbol(symbol):
            log(f"[{symbol}] stall close failed; re-placing protective stop")
            pos.hard_stop_id = await self.backend.place_stop(
                symbol, pos.shares, self._protective_stop_price(pos)
            )
            return
        await self._handle_exit(symbol, pos, "stall", wait_for_fills=True)

    @staticmethod
    def _protective_stop_price(pos: ActivePosition) -> float:
        """Hard-stop level for a position: breakeven once ratcheted, else the
        original vol-scaled stop off entry."""
        if pos.breakeven_moved:
            return round(pos.entry_price, 2)
        return round(pos.entry_price * (1 - pos.stop_pct), 2)

    async def _rearm_hard_stop(self, pos: ActivePosition, reason: str) -> None:
        """Fallback when a trailing stop can't be placed: drop back to a hard
        stop and the un-graduated state, so the position is never left without
        protection and the monitor retries graduation on its next pass."""
        stop_price = self._protective_stop_price(pos)
        pos.hard_stop_id = await self.backend.place_stop(pos.symbol, pos.shares, stop_price)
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
        width_mult = TRAIL_TIERS[0][1]
        for threshold, mult in TRAIL_TIERS:
            if r_multiple >= threshold:
                width_mult = mult
        trail = width_mult * stop_pct * 100.0  # percent of price
        return round(min(max(trail, TRAIL_MIN_PCT), TRAIL_MAX_PCT), 2)

    async def _graduate_to_trailing(
        self, pos: ActivePosition, unrealized: float, pnl_pct: float
    ) -> None:
        # Cancel hard stop, then place trailing. Brief unprotected window is the
        # simplest safe transition (two live SELL stops would over-sell).
        await self.backend.cancel(pos.hard_stop_id)
        pos.hard_stop_id = None

        trail = self._trail_pct_for_profit(pnl_pct, pos.stop_pct)
        new_id = await self.backend.place_trailing(pos.symbol, pos.shares, trail)
        if new_id is None:
            # Never leave the position naked: put the hard stop back and stay
            # un-graduated so the next monitor pass retries the graduation.
            await self._rearm_hard_stop(pos, f"trailing {trail}% placement failed")
            return
        pos.trailing_id = new_id
        pos.trailing_placed = True
        pos.trail_pct = trail
        log(f"[{pos.symbol}] +{unrealized:.2f} ({pnl_pct * 100:.2f}%) -> trailing {trail}% placed")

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
            await self.backend.cancel(pos.tp_id)
            pos.tp_id, pos.tp_remaining = None, 0
        # Cancel-then-replace (brief unprotected window, same as graduation).
        await self.backend.cancel(pos.trailing_id)
        new_id = await self.backend.place_trailing(pos.symbol, pos.shares, target)
        if new_id is None:
            # The old trail is already cancelled: restore it at its previous
            # width, else fall back to a hard stop (re-graduates next pass).
            restored = await self.backend.place_trailing(pos.symbol, pos.shares, pos.trail_pct)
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
                if market_session(now_ny()) in SESSIONS:
                    symbols = await self.fetch_top_trade_rate()
                    await self.evaluate_candidates(symbols)
            except Exception as e:
                log(f"scan loop error: {e}")
            await asyncio.sleep(POLL_INTERVAL_SECONDS)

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
            f"max_open={MAX_OPEN_POSITIONS or 'none'} "
            f"new/scan={MAX_NEW_PER_SCAN} regime_gate={REGIME_GATE} native_exits={NATIVE_EXITS} "
            f"min_rvol={MIN_RVOL} flow_confirm={FLOW_CONFIRM} | "
            f"daily_loss_limit={DAILY_LOSS_LIMIT} risk/trade=${RISK_PER_TRADE} "
            f"max_notional=${MAX_NOTIONAL} stop={STOP_VOL_MULT}x30mVol "
            f"bank-half@{BREAKEVEN_FRACTION}xStop trail@{TRAIL_TRIGGER_FRACTION}xStop"
        )
        # Scanning and monitoring run independently so a slow scan never starves
        # position monitoring.
        try:
            await asyncio.gather(self._scan_loop(), self._monitor_loop())
        finally:
            self._save_open_trades()


def main() -> None:
    run_algo(TopTradeRateAlgo(), log)


if __name__ == "__main__":
    main()
