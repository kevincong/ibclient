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
  * the score is the mean of returns over several windows (``DM_LOOKBACKS``,
    default 42,126,252 sessions = 2 / 6 / 12 months: the best tested so far);
    empty = the classic 12-month return

The canonical GEM rebalances monthly; evaluating daily inside a late-session
window with the hysteresis margin trades the same signal with the same (very
low) turnover while reacting to regime breaks without waiting for month-end.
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
from datetime import date, time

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
    session,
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
EXIT_PNL_READS = 3  # executions reads (1 s apart) for a sell's realized P&L (it comes with the commission report)
DECIDE_START = time(15, 40)  # decide near the close, on nearly-final daily bars
DECIDE_END = time(15, 55)

# Signal
LOOKBACK_DURATION = "1 Y"  # ~252 daily bars = the canonical 12-month window
MIN_BARS = 200  # enough history to call it a 12-month return
# Challenger needs this much more return (score) than the incumbent to displace it.
# Defaults = the best configuration tested so far (results/dm_cadence, 2026-11-25 #83):
# mean of 2 / 6 / 12-month returns with a 1% margin beat the 12-month / 0.5% rule in the
# 2008-16 tune (mean Sharpe over 10 pairs 0.506 vs 0.433) and the 2017-26 judge (7 of 10
# unseen pairs up, median +0.087; SCHX/EFA 0.54 -> 0.68). DM_LOOKBACKS= (empty) and
# DM_MARGIN=0.005 give the classic 12-month rule back.
SWITCH_MARGIN = float(os.environ.get("DM_MARGIN", "0.01"))
if not 0 <= SWITCH_MARGIN < 0.2:
    raise ValueError(f"DM_MARGIN must be 0-0.2 (a fraction), not {SWITCH_MARGIN}")
# Sessions, comma-separated: the score is the mean return over these windows.
# Empty: the 12-month return.
LOOKBACKS = [int(n) for n in os.environ.get("DM_LOOKBACKS", "42,126,252").split(",") if n.strip()]
if any(not 1 <= n <= 750 for n in LOOKBACKS):
    raise ValueError(f"DM_LOOKBACKS must be 1-750 sessions each, not {LOOKBACKS}")


def history_duration() -> str:
    """IB duration that covers the longest window (years of about 252 sessions)."""
    if not LOOKBACKS:
        return LOOKBACK_DURATION
    return f"{max(LOOKBACKS) // 240 + 1} Y"


# Sizing / execution
TARGET_NOTIONAL = float(os.environ.get("DM_NOTIONAL", "2000"))
QUOTE_BUFFER_PCT = 0.0005  # cross the touch by 0.05%
LIMIT_SLIPPAGE_PCT = 0.002  # fallback buffer when no live bid/ask
MAX_SPREAD_PCT = 0.0015  # these books are penny-wide; wider means bad data

# Dated lines: it decides about the same minute each day, so a time-only stamp wouldn't wrap
# between days and scripts/pnl_check.py would read one day's lines as the next's (12-09 -> 12-10).
log = make_logger("etf_dual_momentum", time_fmt="%m-%d %H:%M:%S")


def decide_window_label(now=None) -> str:
    """The decide window as it applies today (shifted on an early-close day), for the banner."""
    now = now or now_ny()
    start, end = close_shifted(DECIDE_START, now), close_shifted(DECIDE_END, now)
    return f"{start:%H:%M}-{end:%H:%M}"


def _realized(held: dict, filled: int, price, net: float | None = None) -> str:
    """` (fills @ <fill>) realized=<P&L>` for a sell of ``filled`` of the long ``held``, so the
    run-log summary and scripts/pnl_check.py can check the scorecard: ``net`` = IB's realized
    P&L of the sell's fills, after both commissions; without it an estimate (``est.``) at the
    fills' average against IB's average cost, which carries the entry commission: neither
    gross nor net. Empty when nothing filled or a price is missing."""
    if not filled or not price:
        return ""
    if net is not None:
        return f" (fills @ {float(price):.2f}) realized={net:+.2f} net"
    cost = held.get("avgCost")
    if not cost:
        return ""
    pnl = (float(price) - float(cost)) * filled
    return f" (fills @ {float(price):.2f}) realized={pnl:+.2f} est."


class EtfDualMomentumAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="etf_dual_momentum")
        self.holding: str | None = None
        self._decided_day: date | None = None
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- signal ---

    async def _momentum(self, symbol: str) -> float | None:
        """The symbol's score: its 12-month return, or with DM_LOOKBACKS the mean
        of its returns over those windows. None without enough history."""
        bars = await self.backend.history(symbol, "1 day", history_duration(), use_rth=True)
        closes = [b["close"] for b in bars if b.get("close") and b["close"] > 0]
        need = max(LOOKBACKS) + 1 if LOOKBACKS else MIN_BARS
        if len(closes) < need:
            log(f"[{symbol}] only {len(closes)} daily bars; need {need} — skipping signal")
            return None
        if LOOKBACKS:
            return sum(closes[-1] / closes[-1 - n] - 1.0 for n in LOOKBACKS) / len(LOOKBACKS)
        return closes[-1] / closes[0] - 1.0

    async def _pick_target(self) -> str | None:
        """The asset dual momentum says to hold right now, or None if the
        signal can't be computed (missing history on any leg)."""
        returns: dict[str, float] = {}
        for symbol in [*RISK_SYMBOLS, CASH_PROXY]:
            r = await self._momentum(symbol)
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
            f"{'/'.join(map(str, LOOKBACKS)) + ' session' if LOOKBACKS else '12m'} returns: "
            + " ".join(f"{s}={returns[s] * 100:+.1f}%" for s in RISK_SYMBOLS)
            + f" {CASH_PROXY}={hurdle * 100:+.1f}% -> target {target}"
        )
        return target

    # --- execution ---

    async def _limit_price(
        self, symbol: str, action: str, any_spread: bool = False
    ) -> float | None:
        """Marketable limit off the live touch; None when the spread gate or
        missing quote says don't trade."""
        quote = await self.backend.quote(symbol)
        if not quote:
            return None
        spread = quote.get("spread_pct")
        if not any_spread and spread is not None and spread > MAX_SPREAD_PCT:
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

    async def _sell_holding(
        self, positions: dict[str, dict] | None, any_spread: bool = False
    ) -> bool:
        if positions is None:
            return False  # unknown isn't flat: retried next cycle
        symbol = self.holding
        held = positions.get(symbol, {})
        shares = int(held.get("position") or 0)
        if shares <= 0:
            self.holding = None
            return True
        limit_price = await self._limit_price(symbol, "SELL", any_spread)
        if limit_price is None:
            return False
        flags = order_flags(session(now_ny()))
        result = await self.backend.fill_limit(symbol, "SELL", shares, limit_price, **flags)
        filled = int(result.get("filled") or 0) if result else 0
        net = None
        if 0 < filled <= shares:  # a sell of the long only closes shares
            net = await fills.read_order_realized(
                self.backend.executions, (result or {}).get("orderId"), filled, EXIT_PNL_READS
            )
        realized = _realized(held, filled, (result or {}).get("avgFillPrice"), net)
        if filled < shares:
            log(
                f"[{symbol}] rotation sell partial/unfilled {filled}/{shares}{realized};"
                " retrying next cycle"
            )
            return False
        log(f"[{symbol}] rotated out: SOLD {shares} @ ~{limit_price:.2f}{realized}")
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

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt an existing long in the universe so a restart doesn't
        double-buy; largest position wins if several exist."""
        positions = await self.backend.owned_positions_answered()
        universe = [*RISK_SYMBOLS, DEFENSIVE_SYMBOL]
        held = [
            (s, p) for s, p in positions.items() if s in universe and (p.get("position") or 0) > 0
        ]
        if held:
            held.sort(key=lambda sp: sp[1].get("marketValue") or 0, reverse=True)
            self.holding = held[0][0]
            log(f"adopted existing holding: {self.holding} x{int(held[0][1]['position'])}")

    # --- main loop ---

    async def _cycle(self) -> None:
        # First allocation happens on the next RTH cycle after startup instead
        # of waiting for the decision window; after that, once a day near the
        # close (where the daily-bar signal is nearly final).
        today = now_ny().date()
        if self._decided_day == today:
            return
        if not is_rth(now_ny()):
            return
        if self.holding is not None and not self._in_decision_window():
            return

        target = await self._pick_target()
        if target is None:
            return
        self._decided_day = today
        await self._rebalance(target)

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal): asked for by hand, so at
        any hour and at any spread."""
        if self.holding:
            await self._sell_holding(await self.backend.owned_positions(), any_spread=True)

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | risk={','.join(RISK_SYMBOLS)} "
            f"defensive={DEFENSIVE_SYMBOL} hurdle={CASH_PROXY} "
            f"notional=${TARGET_NOTIONAL:.0f} margin={SWITCH_MARGIN * 100:.1f}% "
            f"lookbacks={','.join(map(str, LOOKBACKS)) or '12m'} "
            f"decide {decide_window_label()} ET"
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
