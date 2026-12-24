"""ETF pairs statistical-arbitrage algo.

The classic market-neutral desk strategy: Gatev, Goetzmann & Rouwenhorst's
pairs trading (RFS 2006 — up to ~11% annualized excess on the distance rule)
executed the way Avellaneda & Lee (2010) formalized it — trade the z-score of
a hedged spread between two cointegrated instruments. Long the cheap leg,
short the rich leg, collect the reconvergence; being long-short, it carries
almost no market direction.

Per pair (default XLK:QQQ and EWA:EWC), computed on daily closes:
  * rolling OLS hedge ratio beta of log(A) on log(B) over LOOKBACK_DAYS
  * spread_t = log(A_t) - beta * log(B_t); z = (spread - mean) / stdev
  * ENTER when |z| >= ENTRY_Z: sell the rich leg / buy the cheap leg, equal
    dollars per leg (GGR's $1-vs-$1 convention)
  * EXIT on convergence (|z| <= EXIT_Z), a structural-break stop
    (|z| >= STOP_Z — "cointegrated until it isn't" is how pairs desks die),
    a dollar stop on the combined legs, or a time stop (GGR found most
    convergence inside a few weeks; a spread still wide after MAX_HOLD_DAYS
    has probably broken)

Second book, the residual book (Avellaneda & Lee 2010, section 4: stocks vs
their sector ETF; on by default, ``PAIR_RESIDUAL=0`` turns it off). Once a day
just before the close (RES_DECIDE_START..RES_DECIDE_END, moved by early
closes) each stock of ``PAIR_RESIDUAL_UNIVERSE`` (sector ETF: stocks) gets an
s-score from its last RES_WINDOW daily returns against its ETF's: OLS beta,
cumulative residual X, AR(1) fit of X; usable only if it mean-reverts within
~30 days (kappa = -ln(b) x 252 > 252/30); s = (X_last - m) / sigma_eq.
  * open long stock / short beta x ETF when s < -RES_ENTRY_S, short stock /
    long ETF when s > +RES_ENTRY_S; close a long when s > RES_EXIT_LONG, a
    short when s < RES_EXIT_SHORT, either when the fit becomes unusable
  * RES_LEG_NOTIONAL per stock; the ETF hedges are netted per ETF and
    re-sized daily from the stocks actually held (beta x stock dollars)
  * the book is the algo's own positions (ledger), so a restart resumes it
Backtest (backtest/results/al1, daily adjusted closes, 9 sectors x 10 large
caps, 5 bp per unit turnover): the configuration is the pre-registered tune
pick (2007-2016: net Sharpe +0.29, almost all of it 2008); it FAILED its
judge (2017-2025-10: Sharpe -0.37, 4 of 9 years positive). It runs on paper
at the user's request (2026-11-26) to be judged on real fills.

Requirements: a margin account that can short the B-side ETFs (all defaults
are easy borrows). Holds span days, so this algo does NOT flatten at the
close — positions ride overnight by design and are re-adopted on restart.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP.

Run (backend must be up):
    python backend/algo/pairs_stat_arb_algo.py
"""

import asyncio
import itertools
import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from utils import (
    BACKEND_URL,
    BackendClient,
    close_shifted,
    fills,
    is_rth,
    make_logger,
    now_ny,
    order_flags,
    run_algo,
    run_logger,
    session,
)

# Pairs as A:B, comma-separated. Same-industry / same-index ETFs whose spread
# has a reason to mean-revert: XLK vs QQQ (tech sector vs Nasdaq-100), EWA vs
# EWC (the commodity-economy pair from the cointegration literature).
PAIRS: list[tuple[str, str]] = [
    (a.strip().upper(), b.strip().upper())
    for spec in os.environ.get("PAIR_SYMBOLS", "XLK:QQQ,EWA:EWC").split(",")
    if ":" in spec
    for a, b in [spec.split(":", 1)]
]

# Cadence / session. The signal is daily-close mean reversion, so it only
# needs occasional looks — but exits are checked every cycle while a pair is
# open (a z-stop that waits an hour isn't a stop).
CYCLE_SECONDS = 300
ENTRY_START = time(10, 0)  # let the open settle before trusting the spread
ENTRY_END = time(15, 30)

# Signal
LOOKBACK_DAYS = 90  # rolling window for beta / mean / stdev
MIN_DAYS = 60  # minimum aligned history to trade a pair
ENTRY_Z = 2.0  # GGR's two-sigma divergence trigger
EXIT_Z = 0.5  # converged: take the reconvergence, don't demand zero
STOP_Z = 3.5  # structural break — the relationship, not the entry, was wrong
MAX_HOLD_DAYS = 15

# Sizing / risk
LEG_NOTIONAL = float(os.environ.get("PAIR_NOTIONAL", "1000"))  # per leg, per pair
EXIT_PNL_READS = 3  # executions reads (1 s apart) for a closing order's realized P&L (it comes with the commission report)
PAIR_STOP_DOLLARS = -60.0  # combined-leg unrealized stop (~3% of pair notional)
COOLDOWN_HOURS = 12  # after any exit, let the spread establish a new regime

# Execution
QUOTE_BUFFER_PCT = 0.0005
LIMIT_SLIPPAGE_PCT = 0.002
MAX_SPREAD_PCT = 0.0015  # per leg; wide books make the hedge legs slip apart
# A partial fill that leaves the legs more than this far apart in dollars is trimmed back to
# equal dollars (the pair is hedged at equal dollars per leg).
LEG_BALANCE_TOL = 0.15

# --- residual book (Avellaneda-Lee: stock vs its sector ETF) ---
# Default universe: the backtest's 9 SPDR sectors x 10 large caps minus every
# symbol another paper algo trades (IB nets an account's shares): no XLK
# (this algo's ETF pair) or XLI (rsi_pullback) sector, no JPM / XOM / PFE /
# LLY / UNH / HD / WMT / COST (news_sentiment) or AMZN (ORB).
RES_DEFAULT_UNIVERSE = (
    "XLF:BAC|WFC|C|GS|MS|AXP|USB|PNC|SCHW,"
    "XLE:CVX|COP|SLB|EOG|OXY|HAL|VLO|APA|DVN,"
    "XLV:JNJ|MRK|ABT|AMGN|GILD|BMY|MDT,"
    "XLY:LOW|MCD|NKE|SBUX|TGT|F|EBAY|BKNG,"
    "XLP:PG|KO|PEP|MO|CL|KMB|GIS|SYY,"
    "XLU:DUK|SO|NEE|D|AEP|EXC|SRE|XEL|ED|PEG,"
    "XLB:LIN|DD|NEM|FCX|NUE|APD|ECL|IP|VMC|MLM"
)


def parse_universe(spec: str) -> dict[str, str]:
    """``"ETF:S1|S2,ETF2:S3"`` -> {stock: its ETF}."""
    out: dict[str, str] = {}
    for part in spec.split(","):
        if ":" not in part:
            continue
        etf, stocks = part.split(":", 1)
        for stock in stocks.split("|"):
            if stock.strip():
                out[stock.strip().upper()] = etf.strip().upper()
    return out


RES_ENABLED = os.environ.get("PAIR_RESIDUAL", "1") != "0"
RES_UNIVERSE = parse_universe(os.environ.get("PAIR_RESIDUAL_UNIVERSE", RES_DEFAULT_UNIVERSE))
RES_WINDOW = 60  # daily returns in each fit
RES_KAPPA_MIN = 252 / 30  # must revert within ~30 sessions
RES_ENTRY_S = float(os.environ.get("PAIR_RESIDUAL_ENTRY_S", "1.5"))  # tune pick of 1.0..2.0
RES_EXIT_LONG = -0.5  # A-L's close levels
RES_EXIT_SHORT = 0.75
RES_LEG_NOTIONAL = float(os.environ.get("PAIR_RESIDUAL_NOTIONAL", "2000"))  # per stock
RES_DECIDE_START = time(15, 50)  # decide on (nearly) the close, as the backtest did
RES_DECIDE_END = time(15, 57)
RES_HEDGE_MIN_CHANGE = 0.05  # re-size a hedge only past 5% of its target (or to/from 0)

# Dated lines: it decides about the same minute each day, so a time-only stamp wouldn't wrap
# between days and scripts/pnl_check.py would read one day's lines as the next's (12-09 -> 12-10).
log = make_logger("pairs_stat_arb", time_fmt="%m-%d %H:%M:%S")


def residual_sscore(stock: list[float], etf: list[float]) -> tuple[float, float] | None:
    """(s, beta) from aligned closes (oldest first, RES_WINDOW + 1 of them),
    or None when the residual does not mean-revert fast enough to trade."""
    if len(stock) != len(etf) or len(stock) < 3 or min(stock + etf) <= 0:
        return None
    rs = [math.log(b / a) for a, b in itertools.pairwise(stock)]
    re_ = [math.log(b / a) for a, b in itertools.pairwise(etf)]
    n = len(rs)
    me, mr = sum(re_) / n, sum(rs) / n
    ve = sum((x - me) ** 2 for x in re_)
    if ve <= 0:
        return None
    beta = sum((x - me) * (y - mr) for x, y in zip(re_, rs, strict=True)) / ve
    alpha = mr - beta * me
    cum, xs = 0.0, []
    for x, y in zip(re_, rs, strict=True):
        cum += y - alpha - beta * x
        xs.append(cum)
    x0, x1 = xs[:-1], xs[1:]
    m0, m1 = sum(x0) / len(x0), sum(x1) / len(x1)
    v0 = sum((x - m0) ** 2 for x in x0)
    if v0 <= 0:
        return None
    b = sum((x - m0) * (y - m1) for x, y in zip(x0, x1, strict=True)) / v0
    a = m1 - b * m0
    if not 0 < b < 1 or -math.log(b) * 252 <= RES_KAPPA_MIN:
        return None
    res = [y - a - b * x for x, y in zip(x0, x1, strict=True)]
    if len(res) <= 2:
        return None
    var = sum(r * r for r in res) / (len(res) - 2)
    sigma_eq = math.sqrt(var / (1 - b * b))
    if sigma_eq <= 0:
        return None
    return (xs[-1] - a / (1 - b)) / sigma_eq, beta


def residual_side(held: int, s: float | None) -> int:
    """The stock side to hold after today's s-score: +1 long, -1 short, 0 flat.
    ``held`` is the side held now; None = the fit is unusable today."""
    if s is None:
        return 0
    if held > 0 and s <= RES_EXIT_LONG:
        return 1
    if held < 0 and s >= RES_EXIT_SHORT:
        return -1
    # flat, or just closed: the same day's score may open a new side (as backtested)
    return 1 if s < -RES_ENTRY_S else -1 if s > RES_ENTRY_S else 0


@dataclass
class SpreadStats:
    beta: float
    z: float
    price_a: float
    price_b: float


@dataclass
class OpenPair:
    sym_a: str
    sym_b: str
    direction: str  # "short_a" (A rich) or "long_a" (A cheap)
    shares_a: int
    shares_b: int
    entry_time: datetime


ENTRIES_FILE = "pairs_stat_arb.entries.json"  # "A|B" -> entry time, for the 15-day time stop


class PairsStatArbAlgo:
    def _entries_path(self) -> str:
        return os.path.join(run_logger.LOG_DIR, ENTRIES_FILE)

    def _persist_entries(self) -> None:
        """Save each open pair's entry time, so a restart keeps its time stop
        running instead of starting the 15 days over."""
        try:
            data = {f"{a}|{b}": p.entry_time.isoformat() for (a, b), p in self.open_pairs.items()}
            run_logger.write_atomic(
                self._entries_path(), json.dumps(data, indent=1, sort_keys=True)
            )
        except OSError as e:
            log(f"could not save pair entry times: {e}")

    def _saved_entry_time(self, key: tuple[str, str]) -> datetime | None:
        try:
            with open(self._entries_path()) as f:
                return datetime.fromisoformat(json.load(f)[f"{key[0]}|{key[1]}"])
        except OSError, KeyError, ValueError, TypeError:
            return None

    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="pairs_stat_arb")
        self.open_pairs: dict[tuple[str, str], OpenPair] = {}
        self.cooldowns: dict[tuple[str, str], datetime] = {}
        self._running = False
        # residual book: prior sessions' closes (fetched once a day), last fits
        self.res_closes: dict[str, dict[str, float]] = {}
        self.res_closes_day: str | None = None
        self.res_decided_day: str | None = None
        self.res_betas: dict[str, float] = {}

    async def close(self) -> None:
        await self.backend.aclose()

    # --- signal ---

    async def _daily_closes(self, symbol: str) -> dict[str, float]:
        bars = await self.backend.history(symbol, "1 day", "6 M", use_rth=True)
        return {
            str(b["date"])[:10]: float(b["close"])
            for b in bars
            if b.get("close") and b["close"] > 0
        }

    async def _spread_stats(self, sym_a: str, sym_b: str) -> SpreadStats | None:
        closes_a = await self._daily_closes(sym_a)
        closes_b = await self._daily_closes(sym_b)
        days = sorted(set(closes_a) & set(closes_b))[-LOOKBACK_DAYS:]
        if len(days) < MIN_DAYS:
            return None
        ys = [math.log(closes_a[d]) for d in days]  # log A
        xs = [math.log(closes_b[d]) for d in days]  # log B

        n = len(days)
        mean_x = sum(xs) / n
        mean_y = sum(ys) / n
        var_x = sum((x - mean_x) ** 2 for x in xs)
        if var_x <= 0:
            return None
        beta = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / var_x

        spreads = [y - beta * x for x, y in zip(xs, ys, strict=True)]
        mean_s = sum(spreads) / n
        std_s = math.sqrt(sum((s - mean_s) ** 2 for s in spreads) / n)
        if std_s <= 0:
            return None
        return SpreadStats(
            beta=beta,
            z=(spreads[-1] - mean_s) / std_s,
            price_a=closes_a[days[-1]],
            price_b=closes_b[days[-1]],
        )

    # --- execution ---

    async def _marketable_leg(
        self, symbol: str, action: str, shares: int, gate_spread: bool
    ) -> int:
        """One leg at a marketable limit, routed for the hour (a flatten may come after the close);
        returns shares filled (0 on skip/miss). Entries gate on spread; exits never do (getting flat
        beats price)."""
        quote = await self.backend.quote(symbol)
        if not quote:
            return 0
        spread = quote.get("spread_pct")
        if gate_spread and spread is not None and spread > MAX_SPREAD_PCT:
            log(f"[{symbol}] leg skipped: spread {spread * 100:.2f}% > {MAX_SPREAD_PCT * 100:.2f}%")
            return 0
        ref = quote.get("ask") if action == "BUY" else quote.get("bid")
        buffer = QUOTE_BUFFER_PCT if ref else LIMIT_SLIPPAGE_PCT
        ref = ref or quote.get("last")
        if not ref:
            return 0
        sign = 1 if action == "BUY" else -1
        limit_price = round(ref * (1 + sign * buffer), 2)
        held = (await self.backend.owned_positions() or {}).get(symbol, {})  # for its P&L line only
        flags = order_flags(session(now_ny()))
        result = await self.backend.fill_limit(symbol, action, shares, limit_price, **flags)
        filled = int(result.get("filled") or 0) if result else 0
        await self._log_realized(symbol, held, sign, filled, result or {})
        return filled

    async def _log_realized(
        self, symbol: str, held: dict, sign: int, filled: int, result: dict
    ) -> None:
        """A fill that shrinks the algo's own position logs its P&L (``realized=``), so the
        run-log summary and pnl_check can check the scorecard: pair closes, trims, residual
        closes and hedge cuts alike. ``net`` = IB's realized P&L of the order's fills, after
        both commissions; until IB reports it (or for an order that also opened shares) an
        estimate (``est.``) against IB's average cost, which carries the entry commission:
        neither gross nor net (12-07: $1 a trade under gross)."""
        position = float(held.get("position") or 0)
        cost, price = held.get("avgCost"), result.get("avgFillPrice")
        closed = min(filled, abs(position)) if position * sign < 0 else 0
        if not closed or not price:
            return
        net = None
        if closed == filled:
            net = await fills.read_order_realized(
                self.backend.executions, result.get("orderId"), filled, EXIT_PNL_READS
            )
        if net is not None:
            how = f"realized={net:+.2f} net"
        elif cost:
            how = f"realized={(float(price) - float(cost)) * closed * (1 if position > 0 else -1):+.2f} est."
        else:
            return
        log(f"[{symbol}] closed {closed:g} of {abs(position):g} @ {float(price):.2f} {how}")

    async def _balance_legs(
        self, leg_a: tuple[str, str, int, float], leg_b: tuple[str, str, int, float]
    ) -> tuple[int, int]:
        """After a partial fill: trim the larger leg back to the smaller one's
        dollars, so the pair isn't left net long / short. Each leg is
        (symbol, entry action, shares filled, price). Returns the shares held."""
        legs = [list(leg_a), list(leg_b)]
        dollars = [leg[2] * leg[3] for leg in legs]
        small, big = min(dollars), max(dollars)
        if small <= 0 or big <= small * (1 + LEG_BALANCE_TOL):
            return leg_a[2], leg_b[2]
        over = legs[dollars.index(big)]
        symbol, action, filled, price = over
        excess = filled - max(1, round(small / price))  # nearest whole shares, not always down
        if excess >= 1:
            unwind = "SELL" if action == "BUY" else "BUY"
            log(f"[{symbol}] partial fill left the legs unequal: trimming {excess} of {filled}")
            over[2] = filled - await self._marketable_leg(symbol, unwind, excess, gate_spread=False)
        return legs[0][2], legs[1][2]

    async def _try_enter(self, sym_a: str, sym_b: str) -> None:
        if not await self.backend.market_data_live():
            return  # no new positions on delayed/frozen prices
        stats = await self._spread_stats(sym_a, sym_b)
        if stats is None or abs(stats.z) < ENTRY_Z or abs(stats.z) >= STOP_Z:
            return  # no divergence, or already past the break level — stale trade

        if stats.z > 0:  # A rich vs B: short A, long B
            direction, action_a, action_b = "short_a", "SELL", "BUY"
        else:  # A cheap vs B: long A, short B
            direction, action_a, action_b = "long_a", "BUY", "SELL"
        shares_a = int(LEG_NOTIONAL // stats.price_a)
        shares_b = int(LEG_NOTIONAL // stats.price_b)
        if shares_a < 1 or shares_b < 1:
            return

        log(
            f"[{sym_a}/{sym_b}] divergence z={stats.z:+.2f} beta={stats.beta:.2f}: "
            f"{action_a} {shares_a} {sym_a} / {action_b} {shares_b} {sym_b}"
        )
        filled_a = await self._marketable_leg(sym_a, action_a, shares_a, gate_spread=True)
        if filled_a <= 0:
            return
        filled_b = await self._marketable_leg(sym_b, action_b, shares_b, gate_spread=True)
        if filled_b <= 0:
            # Never sit one-legged — that's an outright directional bet, not a
            # pair. Unwind leg A immediately at a marketable limit.
            log(f"[{sym_a}/{sym_b}] leg B missed; unwinding leg A")
            unwind = "SELL" if action_a == "BUY" else "BUY"
            unwound = await self._marketable_leg(sym_a, unwind, filled_a, gate_spread=False)
            left = filled_a - unwound
            if left > 0:
                # The unwind missed (no quote, no fill) or filled part: keep the rest as a
                # one-legged pair, so _monitor closes it each cycle, flatten_owned closes it
                # and a restart adopts it, instead of nothing tracking it.
                self.open_pairs[(sym_a, sym_b)] = OpenPair(
                    sym_a=sym_a,
                    sym_b=sym_b,
                    direction=direction,
                    shares_a=left,
                    shares_b=0,
                    entry_time=now_ny(),
                )
                self._persist_entries()
                log(
                    f"[{sym_a}/{sym_b}] leg A unwind left {left} of {filled_a} {sym_a}: "
                    "tracked as one-legged, closed next cycle"
                )
            return

        if filled_a < shares_a or filled_b < shares_b:
            filled_a, filled_b = await self._balance_legs(
                (sym_a, action_a, filled_a, stats.price_a),
                (sym_b, action_b, filled_b, stats.price_b),
            )
        self.open_pairs[(sym_a, sym_b)] = OpenPair(
            sym_a=sym_a,
            sym_b=sym_b,
            direction=direction,
            shares_a=filled_a,
            shares_b=filled_b,
            entry_time=now_ny(),
        )
        self._persist_entries()
        log(f"[{sym_a}/{sym_b}] pair open ({direction}) {filled_a}/{filled_b} shares")

    async def _close_pair(self, pair: OpenPair, reason: str) -> None:
        key = (pair.sym_a, pair.sym_b)
        action_a = "BUY" if pair.direction == "short_a" else "SELL"
        action_b = "SELL" if pair.direction == "short_a" else "BUY"
        filled_a = filled_b = 0  # a one-legged pair has no shares on the other leg to close
        if pair.shares_a > 0:
            filled_a = await self._marketable_leg(
                pair.sym_a, action_a, pair.shares_a, gate_spread=False
            )
        if pair.shares_b > 0:
            filled_b = await self._marketable_leg(
                pair.sym_b, action_b, pair.shares_b, gate_spread=False
            )
        pair.shares_a -= filled_a
        pair.shares_b -= filled_b
        if pair.shares_a > 0 or pair.shares_b > 0:
            log(
                f"[{pair.sym_a}/{pair.sym_b}] {reason} exit incomplete "
                f"(remaining {pair.shares_a}/{pair.shares_b}); retrying next cycle"
            )
            return
        log(f"[{pair.sym_a}/{pair.sym_b}] pair closed ({reason})")
        self.open_pairs.pop(key, None)
        self._persist_entries()
        self.cooldowns[key] = now_ny()

    # --- residual book ---

    @staticmethod
    def _res_symbols() -> list[str]:
        return sorted(set(RES_UNIVERSE) | set(RES_UNIVERSE.values()))

    async def _res_load_closes(self) -> bool:
        """Prior sessions' dividend-adjusted daily closes, once a day (today's
        bar is dropped: today's price is the live quote at decision time)."""
        today = str(now_ny().date())
        if self.res_closes_day == today:
            return True
        closes: dict[str, dict[str, float]] = {}
        for sym in self._res_symbols():
            bars = await self.backend.history(sym, "1 day", "6 M", use_rth=True, adjusted=True)
            by_day = {
                str(b["date"])[:10]: float(b["close"])
                for b in bars
                if b.get("close") and b["close"] > 0
            }
            by_day.pop(today, None)
            if by_day:
                closes[sym] = by_day
        missing = [sym for sym in self._res_symbols() if sym not in closes]
        if len(missing) > len(self._res_symbols()) // 10:  # backend trouble: try again later
            log(f"residual: daily closes missing for {len(missing)} symbols; retrying")
            return False
        if missing:
            log(f"residual: no daily closes for {','.join(missing)}: skipped today")
        self.res_closes, self.res_closes_day = closes, today
        return True

    async def _res_price(self, symbol: str) -> float | None:
        """Today's price for the fit: the quote's mid, else its last."""
        quote = await self.backend.quote(symbol)
        if not quote:
            return None
        bid, ask = quote.get("bid"), quote.get("ask")
        if bid and ask and 0 < bid <= ask:
            return (bid + ask) / 2
        last = quote.get("last")
        return float(last) if last and last > 0 else None

    def _res_window(self) -> bool:
        now = now_ny()
        return (
            close_shifted(RES_DECIDE_START, now) <= now.time() < close_shifted(RES_DECIDE_END, now)
        )

    async def _res_decide(self) -> None:
        """Once a day in the decision window: score every stock, close and
        open stock legs, then re-size each sector ETF hedge to the stocks held."""
        today = str(now_ny().date())
        if self.res_decided_day == today or not self._res_window():
            return
        if not await self.backend.market_data_live():
            return  # no decisions on delayed / frozen prices; retried next cycle
        if not await self._res_load_closes():
            return
        owned = await self.backend.owned_positions()
        if owned is None:
            return  # unknown isn't flat: retried next cycle
        prices: dict[str, float | None] = {}
        # Stock shares held after today's orders, from the fills themselves:
        # IB's position list lags a fresh fill (seen in the 11-27 e2e: the
        # hedge read no BAC and stayed 0).
        book: dict[str, int] = {}
        opened = closed = 0
        skipped: dict[str, list[str]] = {"short history": [], "no price": []}
        for stock, etf in sorted(RES_UNIVERSE.items()):
            held_sh = int(float(owned.get(stock, {}).get("position") or 0))
            book[stock] = held_sh
            held = (held_sh > 0) - (held_sh < 0)
            cs, ce = self.res_closes.get(stock), self.res_closes.get(etf)
            days = sorted(set(cs or {}) & set(ce or {}))[-RES_WINDOW:]
            if len(days) < RES_WINDOW:
                skipped["short history"].append(stock)
                continue  # not enough data: leave the stock as it is
            for sym in (stock, etf):
                if sym not in prices:
                    prices[sym] = await self._res_price(sym)
            if not prices[stock] or not prices[etf]:
                skipped["no price"].append(stock)
                continue
            fit = residual_sscore(
                [cs[d] for d in days] + [prices[stock]], [ce[d] for d in days] + [prices[etf]]
            )
            s, beta = fit if fit else (None, None)
            if beta is not None:
                self.res_betas[stock] = beta
            side = residual_side(held, s)
            if side == held:
                continue
            score = "unusable fit" if s is None else f"s={s:+.2f}"
            if held:
                action = "SELL" if held > 0 else "BUY"
                filled = await self._marketable_leg(stock, action, abs(held_sh), gate_spread=False)
                book[stock] -= held * int(filled)
                closed += 1
                log(
                    f"[{stock}] residual close {'long' if held > 0 else 'short'} ({score}): "
                    f"{action} {filled}/{abs(held_sh)}"
                )
            if side:
                shares = int(RES_LEG_NOTIONAL // prices[stock])
                if shares >= 1:
                    action = "BUY" if side > 0 else "SELL"
                    filled = await self._marketable_leg(stock, action, shares, gate_spread=True)
                    book[stock] += side * int(filled)
                    opened += filled > 0
                    log(
                        f"[{stock}] residual open {'long' if side > 0 else 'short'} vs {etf} "
                        f"({score}, beta {beta:.2f}): {action} {filled}/{shares}"
                    )
        for why, names in skipped.items():
            if names:
                log(f"residual: skipped {len(names)} stock(s), {why}: {','.join(names)}")
        await self._res_hedge(prices, book, owned)
        self.res_decided_day = today
        held = sum(1 for sh in book.values() if sh)
        log(f"residual: decided ({opened} opened, {closed} closed, {held} stocks held)")

    async def _res_hedge(
        self, prices: dict[str, float | None], book: dict[str, int], owned: dict[str, dict]
    ) -> None:
        """Each sector ETF short / long = -sum(beta x stock dollars held) / ETF
        price, from the stock shares held after today's orders (``book``, from
        the fills: the position list lags them). ``owned``: the positions read before them,
        which no stock order changes for an ETF."""
        for etf in sorted(set(RES_UNIVERSE.values())):
            dollars = 0.0
            for stock, e in RES_UNIVERSE.items():
                shares = float(book.get(stock, 0))
                if e != etf or not shares:
                    continue
                px = prices.get(stock) or await self._res_price(stock)
                if not px:
                    log(f"[{etf}] hedge skipped: no price for {stock}")
                    break
                dollars += self.res_betas.get(stock, 1.0) * shares * px
            else:
                held = int(float(owned.get(etf, {}).get("position") or 0))
                etf_px = prices.get(etf) or await self._res_price(etf)
                if not etf_px:
                    if dollars or held:
                        log(f"[{etf}] hedge skipped: no price")
                    continue
                target = -round(dollars / etf_px)
                delta = target - held
                if not delta:
                    continue
                if target and held and abs(delta) < max(1.0, RES_HEDGE_MIN_CHANGE * abs(target)):
                    continue
                action = "BUY" if delta > 0 else "SELL"
                filled = await self._marketable_leg(etf, action, abs(delta), gate_spread=False)
                log(f"[{etf}] residual hedge {held} -> {target}: {action} {filled}/{abs(delta)}")

    async def _res_flatten(self) -> None:
        owned = await self.backend.owned_positions() or {}  # unread: the flatten asks again
        for sym in self._res_symbols():
            shares = int(float(owned.get(sym, {}).get("position") or 0))
            if shares:
                action = "SELL" if shares > 0 else "BUY"
                await self._marketable_leg(sym, action, abs(shares), gate_spread=False)

    def _sleep_seconds(self) -> float:
        """CYCLE_SECONDS, but wake for the residual decision window."""
        if not RES_ENABLED:
            return CYCLE_SECONDS
        now = now_ny()
        if self.res_decided_day == str(now.date()):
            return CYCLE_SECONDS
        start = datetime.combine(now.date(), close_shifted(RES_DECIDE_START, now), now.tzinfo)
        wait = (start - now).total_seconds()
        return (
            CYCLE_SECONDS if wait > CYCLE_SECONDS or wait <= -420 else max(5.0, min(wait + 1, 60.0))
        )

    # --- management ---

    def _pair_unrealized(self, pair: OpenPair, positions: dict[str, dict]) -> float | None:
        total = 0.0
        for sym in (pair.sym_a, pair.sym_b):
            p = positions.get(sym)
            if p is None:
                return None
            pnl = p.get("unrealizedPNL")
            if pnl is None:
                held = float(p.get("position") or 0)
                market = float(p.get("marketPrice") or 0)
                cost = float(p.get("avgCost") or 0)
                if not market or not cost:
                    return None
                pnl = (market - cost) * held
            total += float(pnl)
        return total

    async def _monitor(self, positions: dict[str, dict]) -> None:
        for key, pair in list(self.open_pairs.items()):
            # A missing leg means a manual close or a rejected short got us
            # one-legged — unwind whatever is left rather than run naked.
            pos_a = float(positions.get(pair.sym_a, {}).get("position") or 0)
            pos_b = float(positions.get(pair.sym_b, {}).get("position") or 0)
            if pos_a == 0 or pos_b == 0:
                if pos_a == 0 and pos_b == 0:
                    log(f"[{pair.sym_a}/{pair.sym_b}] both legs gone (closed externally)")
                    self.open_pairs.pop(key, None)
                    self._persist_entries()
                    self.cooldowns[key] = now_ny()
                else:
                    pair.shares_a = int(abs(pos_a))
                    pair.shares_b = int(abs(pos_b))
                    await self._close_pair(pair, "one-legged")
                continue

            unrealized = self._pair_unrealized(pair, positions)
            if unrealized is not None and unrealized <= PAIR_STOP_DOLLARS:
                await self._close_pair(pair, f"dollar-stop ({unrealized:+.2f})")
                continue

            stats = await self._spread_stats(pair.sym_a, pair.sym_b)
            if stats is not None:
                if abs(stats.z) <= EXIT_Z:
                    await self._close_pair(pair, f"converged (z={stats.z:+.2f})")
                    continue
                if abs(stats.z) >= STOP_Z:
                    await self._close_pair(pair, f"z-stop (z={stats.z:+.2f})")
                    continue
            if now_ny() - pair.entry_time >= timedelta(days=MAX_HOLD_DAYS):
                await self._close_pair(pair, "time-stop")

    # --- gating ---

    def _entry_window(self) -> bool:
        now = now_ny()
        return ENTRY_START <= now.time() < close_shifted(ENTRY_END, now)

    def _in_cooldown(self, key: tuple[str, str]) -> bool:
        since = self.cooldowns.get(key)
        return since is not None and now_ny() < since + timedelta(hours=COOLDOWN_HOURS)

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt pairs whose two legs are still on the book with opposite
        signs, so a restart manages them instead of re-entering on top; and a
        single owned leg (an unwind that missed, the other leg closed) as a
        one-legged pair, which the next cycle or a flatten closes."""
        positions = await self.backend.owned_positions_answered()
        for sym_a, sym_b in PAIRS:
            pos_a = float(positions.get(sym_a, {}).get("position") or 0)
            pos_b = float(positions.get(sym_b, {}).get("position") or 0)
            if pos_a == 0 and pos_b == 0:
                continue
            if pos_a != 0 and pos_b != 0 and (pos_a > 0) == (pos_b > 0):
                continue
            if pos_a != 0:
                direction = "short_a" if pos_a < 0 else "long_a"
            else:  # only leg B: long_a pairs hold B short
                direction = "long_a" if pos_b < 0 else "short_a"
            saved = self._saved_entry_time((sym_a, sym_b))
            self.open_pairs[(sym_a, sym_b)] = OpenPair(
                sym_a=sym_a,
                sym_b=sym_b,
                direction=direction,
                shares_a=int(abs(pos_a)),
                shares_b=int(abs(pos_b)),
                entry_time=saved or now_ny(),
            )
            log(
                f"[{sym_a}/{sym_b}] adopted "
                f"{'open pair' if pos_a and pos_b else 'one-legged pair'} ({direction}) "
                f"{int(abs(pos_a))}/{int(abs(pos_b))} shares, "
                + (
                    f"entered {saved:%Y-%m-%d %H:%M}"
                    if saved
                    else "entry time unknown: clock starts now"
                )
            )
        self._persist_entries()  # adopted pairs keep their time from now on

    # --- main loop ---

    async def _cycle(self) -> None:
        if not is_rth(now_ny()):
            return
        positions = await self.backend.positions_or_none()
        if positions is None:
            return  # unknown isn't flat: try again next cycle
        await self._monitor(positions)
        if RES_ENABLED:
            try:
                now = now_ny()
                if now.time() >= close_shifted(time(15, 0), now):
                    await self._res_load_closes()  # ahead of the decision window
                await self._res_decide()
            except Exception as e:
                log(f"residual book error: {e}")

        if not self._entry_window():
            return
        for sym_a, sym_b in PAIRS:
            key = (sym_a, sym_b)
            if key in self.open_pairs or self._in_cooldown(key):
                continue
            # Any outside position in either leg means this pair isn't ours
            # to trade — sizing on top of foreign inventory breaks the hedge.
            if float(positions.get(sym_a, {}).get("position") or 0) != 0:
                continue
            if float(positions.get(sym_b, {}).get("position") or 0) != 0:
                continue
            try:
                await self._try_enter(sym_a, sym_b)
            except Exception as e:
                log(f"[{sym_a}/{sym_b}] entry check error: {e}")

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        for pair in list(self.open_pairs.values()):
            await self._close_pair(pair, "flatten")
        if RES_ENABLED:
            await self._res_flatten()

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | pairs="
            + ",".join(f"{a}:{b}" for a, b in PAIRS)
            + f" leg=${LEG_NOTIONAL:.0f} enter@|z|>={ENTRY_Z} exit@|z|<={EXIT_Z} "
            f"stop@|z|>={STOP_Z} time-stop={MAX_HOLD_DAYS}d"
            + (
                f" | residual book: {len(RES_UNIVERSE)} stocks vs "
                f"{','.join(sorted(set(RES_UNIVERSE.values())))} enter@|s|>{RES_ENTRY_S} "
                f"exit long@s>{RES_EXIT_LONG} short@s<{RES_EXIT_SHORT} leg=${RES_LEG_NOTIONAL:.0f}"
                if RES_ENABLED
                else " | residual book off"
            )
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(self._sleep_seconds())


def main() -> None:
    run_algo(PairsStatArbAlgo(), log)


if __name__ == "__main__":
    main()
