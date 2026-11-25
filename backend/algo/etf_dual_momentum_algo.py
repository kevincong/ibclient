"""Dual-momentum ETF rotation algo.

The most robust institutional strategy that survives retail execution: Gary
Antonacci's dual momentum (GEM) built on the time-series momentum evidence of
Moskowitz, Ooi & Pedersen (JFE 2012) — 12-month momentum replicated across
decades and asset classes. Hold the strongest risk asset while its 12-month
return beats T-bills (absolute momentum); when nothing beats T-bills, hide in
bonds. One position at a time, traded near the close, a handful of trades a
year.

Signal, computed on ~12 months of daily closes:
  * relative momentum: rank the risk ETFs (default SPY vs EFA) by 12-month
    total return
  * absolute momentum: the winner must also beat the T-bill proxy (BIL) over
    the same window, otherwise rotate to the defensive ETF (IEF)
  * a hysteresis margin — the challenger must beat the incumbent by
    SWITCH_MARGIN — keeps near-ties from flip-flopping the book

The canonical GEM rebalances monthly; evaluating daily inside a late-session
window with the hysteresis margin trades the same signal with the same (very
low) turnover while reacting to regime breaks without waiting for month-end.
``DM_DECIDE=monthly`` is the canonical cadence instead: the same decision once
a month, in the window of the month's first session (or the next one, if it
couldn't be made that day while the algo kept running).
There is no protective stop by design: the absolute-momentum filter *is* the
risk control (it's what cut the 2008-style drawdowns in the published
backtests), and multi-month holds don't survive DAY stops anyway.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP.

Run (backend must be up):
    python backend/algo/etf_dual_momentum_algo.py
"""

import asyncio
import os
from datetime import date, time, timedelta

from utils import (
    BACKEND_URL,
    BackendClient,
    close_shifted,
    is_rth,
    is_trading_day,
    make_logger,
    now_ny,
    run_algo,
)

# Universe: deep-liquidity asset-class ETFs. RISK are ranked against each
# other; the winner must beat CASH_PROXY's return or the money sits in
# DEFENSIVE. All symbols must have 12+ months of history.
RISK_SYMBOLS = [
    s.strip().upper() for s in os.environ.get("DM_RISK_SYMBOLS", "SPY,EFA").split(",") if s.strip()
]
DEFENSIVE_SYMBOL = os.environ.get("DM_DEFENSIVE_SYMBOL", "IEF").upper()
CASH_PROXY = os.environ.get("DM_CASH_PROXY", "BIL").upper()  # signal only, never traded

# Cadence / session
CYCLE_SECONDS = 60
DECIDE_START = time(15, 40)  # decide near the close, on nearly-final daily bars
DECIDE_END = time(15, 55)
DECIDE = os.environ.get("DM_DECIDE", "daily").strip().lower()  # daily | monthly
if DECIDE not in ("daily", "monthly"):
    raise ValueError(f"DM_DECIDE must be daily or monthly, not {DECIDE!r}")

# Signal
LOOKBACK_DURATION = "1 Y"  # ~252 daily bars = the canonical 12-month window
MIN_BARS = 200  # enough history to call it a 12-month return
SWITCH_MARGIN = 0.005  # challenger needs +0.5% (12-month) edge to displace

# Sizing / execution
TARGET_NOTIONAL = float(os.environ.get("DM_NOTIONAL", "2000"))
QUOTE_BUFFER_PCT = 0.0005  # cross the touch by 0.05%
LIMIT_SLIPPAGE_PCT = 0.002  # fallback buffer when no live bid/ask
MAX_SPREAD_PCT = 0.0015  # these books are penny-wide; wider means bad data

log = make_logger("etf_dual_momentum")


def month_of(day: date) -> tuple[int, int]:
    return day.year, day.month


def is_first_session(day: date) -> bool:
    """No session of ``day``'s month before it."""
    return not any(is_trading_day(day - timedelta(days=n)) for n in range(1, day.day))


class EtfDualMomentumAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="etf_dual_momentum")
        self.holding: str | None = None
        self._decided_day: date | None = None
        self._decided_month: tuple[int, int] | None = None  # DM_DECIDE=monthly only
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- signal ---

    async def _twelve_month_return(self, symbol: str) -> float | None:
        bars = await self.backend.history(symbol, "1 day", LOOKBACK_DURATION, use_rth=True)
        closes = [b["close"] for b in bars if b.get("close") and b["close"] > 0]
        if len(closes) < MIN_BARS:
            log(f"[{symbol}] only {len(closes)} daily bars; need {MIN_BARS} — skipping signal")
            return None
        return closes[-1] / closes[0] - 1.0

    async def _pick_target(self) -> str | None:
        """The asset dual momentum says to hold right now, or None if the
        signal can't be computed (missing history on any leg)."""
        returns: dict[str, float] = {}
        for symbol in [*RISK_SYMBOLS, CASH_PROXY]:
            r = await self._twelve_month_return(symbol)
            if r is None:
                return None
            returns[symbol] = r

        ranked = sorted(RISK_SYMBOLS, key=lambda s: returns[s], reverse=True)
        winner = ranked[0]
        # Hysteresis: a held risk asset keeps its seat unless the challenger
        # beats it by the margin — near-ties shouldn't pay two spreads.
        if (
            self.holding in RISK_SYMBOLS
            and winner != self.holding
            and returns[winner] - returns[self.holding] < SWITCH_MARGIN
        ):
            winner = self.holding

        hurdle = returns[CASH_PROXY]
        excess = returns[winner] - hurdle
        # Same hysteresis across the T-bill hurdle: clear it decisively to be
        # in risk, fail it decisively to leave; in between, stay put.
        if excess > SWITCH_MARGIN:
            target = winner
        elif excess < -SWITCH_MARGIN:
            target = DEFENSIVE_SYMBOL
        else:
            target = self.holding if self.holding else DEFENSIVE_SYMBOL

        log(
            "12m returns: "
            + " ".join(f"{s}={returns[s] * 100:+.1f}%" for s in RISK_SYMBOLS)
            + f" {CASH_PROXY}={hurdle * 100:+.1f}% -> target {target}"
        )
        return target

    # --- execution ---

    async def _limit_price(self, symbol: str, action: str) -> float | None:
        """Marketable limit off the live touch; None when the spread gate or
        missing quote says don't trade."""
        quote = await self.backend.quote(symbol)
        if not quote:
            return None
        spread = quote.get("spread_pct")
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(f"[{symbol}] skipped: spread {spread * 100:.2f}% > {MAX_SPREAD_PCT * 100:.2f}%")
            return None
        if action == "BUY":
            ref, buffer = quote.get("ask"), QUOTE_BUFFER_PCT
        else:
            ref, buffer = quote.get("bid"), QUOTE_BUFFER_PCT
        if not ref:
            ref, buffer = quote.get("last"), LIMIT_SLIPPAGE_PCT
        if not ref:
            return None
        sign = 1 if action == "BUY" else -1
        return round(ref * (1 + sign * buffer), 2)

    async def _sell_holding(self, positions: dict[str, dict]) -> bool:
        symbol = self.holding
        held = positions.get(symbol, {})
        shares = int(held.get("position") or 0)
        if shares <= 0:
            self.holding = None
            return True
        limit_price = await self._limit_price(symbol, "SELL")
        if limit_price is None:
            return False
        result = await self.backend.fill_limit(symbol, "SELL", shares, limit_price)
        filled = int(result.get("filled") or 0) if result else 0
        if filled < shares:
            log(f"[{symbol}] rotation sell partial/unfilled {filled}/{shares}; retrying next cycle")
            return False
        log(f"[{symbol}] rotated out: SOLD {shares} @ ~{limit_price:.2f}")
        self.holding = None
        return True

    async def _buy_target(self, target: str) -> None:
        limit_price = await self._limit_price(target, "BUY")
        if limit_price is None:
            return
        shares = int(TARGET_NOTIONAL // limit_price)
        if shares < 1:
            log(f"[{target}] notional ${TARGET_NOTIONAL:.0f} buys < 1 share @ {limit_price:.2f}")
            return
        result = await self.backend.fill_limit(target, "BUY", shares, limit_price)
        filled = int(result.get("filled") or 0) if result else 0
        if filled <= 0:
            log(f"[{target}] rotation buy did not fill; retrying next cycle")
            return
        log(f"[{target}] rotated in: BOUGHT {filled} @ ~{limit_price:.2f}")
        self.holding = target

    async def _rebalance(self, target: str) -> None:
        if not await self.backend.market_data_live():
            return  # no new positions on delayed/frozen prices
        if target == self.holding:
            return
        # Own shares only: another algo or a manual order may hold the symbol too.
        positions = await self.backend.owned_positions()
        if self.holding and not await self._sell_holding(positions):
            self._decided_day = None  # sell didn't complete; re-run the decision
            return
        await self._buy_target(target)
        if self.holding != target:
            self._decided_day = None  # buy didn't complete; re-run the decision

    # --- gating ---

    def _in_decision_window(self) -> bool:
        now = now_ny()
        start, end = close_shifted(DECIDE_START, now), close_shifted(DECIDE_END, now)
        return now.weekday() < 5 and start <= now.time() < end

    def _decision_due(self) -> bool:
        return DECIDE == "daily" or self._decided_month != month_of(now_ny().date())

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt an existing long in the universe so a restart doesn't
        double-buy; largest position wins if several exist."""
        positions = await self.backend.owned_positions()
        universe = [*RISK_SYMBOLS, DEFENSIVE_SYMBOL]
        held = [
            (s, p) for s, p in positions.items() if s in universe and (p.get("position") or 0) > 0
        ]
        if held:
            held.sort(key=lambda sp: sp[1].get("marketValue") or 0, reverse=True)
            self.holding = held[0][0]
            log(f"adopted existing holding: {self.holding} x{int(held[0][1]['position'])}")
            # A restart must not add a decision day: mid-month, wait for the next one.
            today = now_ny().date()
            if not is_first_session(today):
                self._decided_month = month_of(today)

    # --- main loop ---

    async def _cycle(self) -> None:
        # First allocation happens on the next RTH cycle after startup instead
        # of waiting for the decision window; after that, once a day (or once a
        # month, DM_DECIDE) near the close, where the daily-bar signal is nearly
        # final.
        today = now_ny().date()
        if self._decided_day == today:
            return
        if not is_rth(now_ny()):
            return
        if self.holding is not None and not (self._decision_due() and self._in_decision_window()):
            return

        target = await self._pick_target()
        if target is None:
            return
        self._decided_day = today
        await self._rebalance(target)
        if self.holding == target:  # otherwise it stays due: not done, retry
            self._decided_month = month_of(today)

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        if self.holding:
            await self._sell_holding(await self.backend.owned_positions())

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | risk={','.join(RISK_SYMBOLS)} "
            f"defensive={DEFENSIVE_SYMBOL} hurdle={CASH_PROXY} "
            f"notional=${TARGET_NOTIONAL:.0f} margin={SWITCH_MARGIN * 100:.1f}% "
            f"decide {DECIDE} {DECIDE_START}-{DECIDE_END} ET"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    run_algo(EtfDualMomentumAlgo(), log)


if __name__ == "__main__":
    main()
