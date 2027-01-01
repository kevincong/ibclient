"""SOXL after a falling day (the default rule), and the SOXL / SOXS momentum switch it replaced.

``SOXL_RULE=after_fall`` (default since 2026-12-28): the morning after QQQ closed more than 0.6% lower,
SOXL is looked at once, at 10:00. If it stands above its own 9:30 open, ~$1,000 of it is bought and held
over the night; it is sold at the next session's open, or a day later each time QQQ fell that much again.
Stop 8% under the entry. Never SOXS. About 30 trades a year, most of them one night long: after a fall
those who had to sell are done, and whoever carries a 3x fund through the night is paid for it. The night
is the risk: SOXL opened 17 to 22% lower four times between June and November 2026, far past any stop.

``SOXL_RULE=momentum``: the old rule. It trades the leveraged semiconductor pair as a regime switch driven by
SOXL momentum (SOXS is its inverse, so one momentum read drives both):

    bullish semis  -> hold SOXL
    bearish semis  -> hold SOXS
    neutral        -> flat

Only one side is held at a time. The stops of both rules (and all of momentum) work across the regular
session, extended hours, and the overnight session. Outside RTH, IBKR only accepts LIMIT orders
flagged for outside-RTH execution (market orders are rejected), so every order
here is a session-configured marketable limit.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP, so it never
competes with the backend/UI for the market-data session.

Risk controls:
  * Orders never rest. Every marketable limit is cancel-replaced — if it doesn't
    fully fill in the wait window the remainder is cancelled immediately, so an
    unfilled order can't fill later as an orphan and accumulate the position.
  * Hard size cap. Entries reconcile the real position first and only top up to
    the target notional, so the book can never drift to 2-3x the intended size.
  * Fail-safe pricing. A snapshot 500/None falls back to the last 1-min bar
    close, then to the last good price, so a price-feed outage neither blinds
    the exit logic nor silently disables the software stop.

Profitability controls (from the 2026-06-26 run review; the last two are momentum's):
  * Limits are priced off the live bid/ask, not a stale "last": buys cross the
    ask, sells cross the bid, with a small buffer. In thin sessions "last" can
    track the wrong side of a wide book, leaving sells resting above the bid
    for many minutes.
  * Spread gate: no NEW entry when the book is wider than MAX_SPREAD_PCT — the
    round-trip cost would dwarf the edge. Exits are never gated.
  * Hysteresis + minimum hold: entering a regime requires a stronger momentum
    reading (ENTER_ROC_THRESHOLD) than staying in it (EXIT_ROC_THRESHOLD), and
    regime-flip exits are deferred for MIN_HOLD_MINUTES. The stop-loss is
    exempt from both. This stops the algo paying the spread to trade noise —
    on 06-26 the one held trade made all the money and every whipsaw lost.
  * Missing data is not a signal: when the bars can't be read, are too few or
    are old (momentum reads 04:00-20:00 bars only, so the night has no signal),
    the regime is unknown, and nothing is opened or flipped. Only the stop acts.
    On 2026-11-24 failed reads counted as NEUTRAL and sent 14 sell orders.

Run (backend must be up):
    python backend/algo/soxl_after_fall_algo.py
"""

import asyncio
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from utils import (
    BACKEND_URL,
    NY,
    BackendClient,
    algo_ref,
    clock,
    ema,
    fills,
    is_trading_day,
    make_logger,
    now_ny,
    order_flags,
    order_work,
    run_algo,
)
from utils import session as market_session

ORDER_REF = algo_ref("soxl_soxs")  # BackendClient(owner="soxl_soxs") tags our orders with this
EXIT_PNL_READS = 3  # executions reads (1 s apart) for the closing fills' realized P&L (it comes with the commission report)

LONG_SYMBOL = "SOXL"  # 3x semiconductor bull
SHORT_SYMBOL = "SOXS"  # 3x semiconductor bear (inverse)

# Cadence
CYCLE_SECONDS = 15

# The rule: "after_fall" or "momentum" (see the top of the file)
RULE = os.environ.get("SOXL_RULE", "after_fall")
if RULE not in ("after_fall", "momentum"):
    raise ValueError(f"SOXL_RULE={RULE!r}: after_fall or momentum")

# after_fall. On days nobody had looked at while the rule was found (2019-01..2024-10, 186 trades) it made +113 bp a
# trade before costs, 88 more than SOXL's usual move over the same hours, and money in each of the six years; in
# 2026-09..11, when SOXL lost over 60%, its 9 trades lost $207. Falls of 0.4 to 0.8% and looks from 9:45 to 10:15 did about as well.
MARKET_SYMBOL = "QQQ"  # read only, never traded here
FALL_PCT = 0.006  # yesterday's close this much under the one before
LOOK_AT = time(10, 0)
LOOK_UNTIL = time(10, 10)  # up to here a late look, or an entry that didn't fill, is as good
SELL_UNKNOWN_AT = time(9, 45)  # QQQ's closes still unreadable: sell, one night is what was planned

# momentum: the signal (computed on SOXL). 1-min bars cut indicator lag ~5x vs 5-min.
BAR_SIZE = "1 min"
BAR_DURATION = "1 D"
EMA_FAST = 9  # ~9 min on 1-min bars
EMA_SLOW = 21  # ~21 min on 1-min bars
ROC_LOOKBACK = 6  # bars (~6 min on 1-min bars)
# Hysteresis: the move needed to ENTER a regime must beat the ~round-trip cost
# (spread + 2x limit buffer), while a held regime persists until momentum
# genuinely reverses past the (narrower) EXIT threshold. One-threshold logic
# flipped BULL->NEUTRAL->BULL on snapshot jitter and churned away the edge.
# 1.5% / 30 min: on 60 days of backtests the old 0.6% / 10 min traded ~14
# round trips a day and paid more in fees than it made; fewer, stronger
# entries lost a quarter as much out of sample.
ENTER_ROC_THRESHOLD = 0.015  # 1.5% directional move to open a regime
EXIT_ROC_THRESHOLD = 0.002  # held regime survives until momentum < 0.2% against it
SIGNAL_MAX_AGE_MINUTES = 5  # older bars are no signal (extended-hours bars have no gaps > 1 min)
# The regime reads 04:00-20:00 bars only. Since 2026-12-06 IB also serves the exchanges' night session (21:00-04:00);
# with those bars in its window the algo traded the night and its day signals changed, and over a year of night bars
# (H-SOXLNIGHT, Nov 2025-Nov 2026, fees counted) that lost more in both halves (-$187, -$4,899 per ~$1k). Without them the
# last bar is old at night, so the regime is unknown there: no entries or regime exits, the stop still acts.
SIGNAL_NIGHT_BARS = os.environ.get("SOXL_NIGHT_BARS", "0") == "1"
SIGNAL_CONFIRM_CYCLES = 2  # regime must persist 2 cycles (~30s) before acting
MIN_HOLD_MINUTES = 30  # no regime-flip exit before this age (stop-loss exempt)

# Sizing / risk
TARGET_NOTIONAL = 1000.0
LIMIT_SLIPPAGE_PCT = 0.005  # fallback marketable-limit buffer (no bid/ask available)
QUOTE_BUFFER_PCT = 0.001  # buffer past the touch when pricing off live bid/ask
MAX_SPREAD_PCT = 0.003  # skip NEW entries when spread/mid exceeds this (0.3%)
STOP_LOSS_PCT = 0.08 if RULE == "after_fall" else 0.03  # software stop; works in every session
COOLDOWN_MINUTES = 3  # block re-entry after a stop fires
# Optional resting disaster stop at IB (SOXL_DISASTER_STOP_PCT, e.g. 0.06; 0 =
# off): a GTC stop-limit that much below the entry, working in regular AND
# extended hours (04:00-20:00), so the position is covered while this process
# or the backend is down. A stop-limit because IB ignores outsideRth on a plain
# stop (tested 2026-11-25); its limit is SOXL_DISASTER_LIMIT_PCT (2%) under the
# trigger, so a gap through both leaves it unfilled. Not the overnight session
# (20:00-04:00, OVERNIGHT venue). Replayed on 2026-04..11 with real quotes, 6%
# fired on 0 of ~900 trades (5%: 3) while a 5 h outage's 1st-percentile loss
# fell from -13..-20% to -6%. In one thin-evening paper test the stop-limit
# triggered 71 s after a trade at the trigger (research log 2026-11-25).
# Left at IB when the algo stops without flattening: close the position by
# hand only after cancelling it, or the stop would sell shares not held.
DISASTER_STOP_PCT = float(os.environ.get("SOXL_DISASTER_STOP_PCT", "0") or 0)
DISASTER_LIMIT_PCT = float(os.environ.get("SOXL_DISASTER_LIMIT_PCT", "0.02") or 0.02)
POSITION_LAG_SECONDS = 60.0  # a missing position right after a fill isn't "gone"
CANCEL_CONFIRM_SECONDS = 5.0  # wait for a cancel to land before selling
DONE_STATES = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}
# Orders never rest: an unfilled (or partially filled) limit is cancelled
# immediately so it can't fill later as an orphan and accumulate the position.
WORKING_ORDER_STATES = {"Submitted", "PreSubmitted", "PendingSubmit", "ApiPending"}

# Sessions (US Eastern)

log = make_logger("soxl_soxs", time_fmt="%m-%d %H:%M:%S")


class HoldingUnknown(Exception):
    """The positions couldn't be read: held or flat, nobody knows."""


@dataclass
class Holding:
    symbol: str
    shares: int
    entry_price: float


class SoxlSoxsMomentumAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="soxl_soxs")
        self._pending_target: str | None = None  # "SOXL" | "SOXS" | None
        self._pending_count = 0
        self._signal_known = True  # to log only the changes
        self._cooldown_until: datetime | None = None
        self._entry_time: datetime | None = None  # for the min-hold gate
        self._running = False
        # Last good price per symbol — fail-safe so a transient price-feed
        # outage neither blinds the exit logic nor disables the software stop.
        self._last_price: dict[str, float] = {}
        self._bought_on: date | None = None  # the day of the last entry, when known
        self._fell: tuple[date, float] | None = None  # (today, QQQ's change on the session before)
        self._said: tuple | None = None  # to log a decision once, not every cycle
        # The resting disaster stop: {"id", "symbol", "shares"} or None.
        self._dstop: dict | None = None

    async def close(self) -> None:
        await self.backend.aclose()

    # --- backend HTTP ---

    async def _last_close(self, symbol: str) -> float | None:
        """Most recent 1-min bar close — fallback when the snapshot endpoint fails."""
        bars = await self.backend.history(symbol, "1 min", "1 D", use_rth=False)
        for bar in reversed(bars):
            close = bar.get("close")
            if close and close == close and close > 0:  # skip None/NaN/<=0
                return float(close)
        return None

    async def _price(self, symbol: str) -> float | None:
        """Live snapshot, with fallbacks so a 500/None never blinds the algo.

        Order of preference: live snapshot -> last 1-min bar close -> last good
        price we cached. The cached value keeps the stop and exit logic working
        through a price-feed outage (the 06-26 run held a position naked for
        ~8 min when /market/price returned 500 and this fell through to None).
        """
        price = await self.backend.price(symbol)
        if price:
            self._last_price[symbol] = price
            return price

        bar_close = await self._last_close(symbol)
        if bar_close:
            self._last_price[symbol] = bar_close
            return bar_close

        cached = self._last_price.get(symbol)
        if cached:
            log(f"[{symbol}] price feed unavailable; using last good {cached:.2f}")
        return cached

    async def _current_holding(self) -> Holding | None:
        """Source of truth for what we hold: the backend portfolio. Raises HoldingUnknown when
        it can't be read: taken for flat, the algo would buy on top of what it holds."""
        positions = await self.backend.owned_positions()
        if positions is None:
            raise HoldingUnknown("positions unreadable")
        for sym, item in positions.items():
            pos = item.get("position") or 0
            if sym in (LONG_SYMBOL, SHORT_SYMBOL) and pos > 0:
                return Holding(
                    symbol=sym,
                    shares=int(pos),
                    entry_price=float(item.get("avgCost") or item.get("marketPrice") or 0.0),
                )
        return None

    # --- momentum signal ---

    @staticmethod
    def _bar_age_minutes(bar: dict) -> float:
        start = datetime.fromisoformat(str(bar["date"]))
        if start.tzinfo is None:
            start = start.replace(tzinfo=NY)
        return (now_ny() - start).total_seconds() / 60.0

    @staticmethod
    def _day_bar(bar: dict) -> bool:
        """A 04:00-20:00 New York bar (not the exchanges' night session)."""
        start = datetime.fromisoformat(str(bar["date"]))
        if start.tzinfo is None:
            start = start.replace(tzinfo=NY)
        return 4 <= start.astimezone(NY).hour < 20

    async def _signal(self, current: str | None) -> str | None:
        """Compute regime from SOXL: BULL | BEAR | NEUTRAL, or None = unknown
        (bars missing, too few or old), which must never open or close anything.

        Hysteresis: opening a regime requires the strong ENTER threshold, but a
        regime we're already holding persists until momentum reverses past the
        narrower EXIT threshold (or the EMA stack flips). This keeps winners
        held through snapshot jitter instead of flipping on every 0.4% wiggle.
        """
        bars = await self.backend.history(LONG_SYMBOL, BAR_SIZE, BAR_DURATION, use_rth=False)
        if not SIGNAL_NIGHT_BARS:
            bars = [b for b in bars if self._day_bar(b)]
        closes = [b["close"] for b in bars if b.get("close")]
        if len(closes) < EMA_SLOW + ROC_LOOKBACK + 1:
            return self._unknown(f"{len(closes)} usable bars")
        age = self._bar_age_minutes(bars[-1])
        if age > SIGNAL_MAX_AGE_MINUTES:
            return self._unknown(f"last bar {age:.0f} min old")
        if not self._signal_known:
            self._signal_known = True
            log("signal known again")

        fast = ema(closes, EMA_FAST)
        slow = ema(closes, EMA_SLOW)
        roc = (closes[-1] - closes[-1 - ROC_LOOKBACK]) / closes[-1 - ROC_LOOKBACK]

        if current == LONG_SYMBOL:
            if fast < slow and roc < -ENTER_ROC_THRESHOLD:
                return "BEAR"  # full reversal: flip
            if fast > slow and roc > -EXIT_ROC_THRESHOLD:
                return "BULL"  # trend intact: stay
            return "NEUTRAL"
        if current == SHORT_SYMBOL:
            if fast > slow and roc > ENTER_ROC_THRESHOLD:
                return "BULL"
            if fast < slow and roc < EXIT_ROC_THRESHOLD:
                return "BEAR"
            return "NEUTRAL"

        if fast > slow and roc > ENTER_ROC_THRESHOLD:
            return "BULL"
        if fast < slow and roc < -ENTER_ROC_THRESHOLD:
            return "BEAR"
        return "NEUTRAL"

    def _unknown(self, why: str) -> None:
        if self._signal_known:
            self._signal_known = False
            log(f"signal unknown ({why}): no entries or regime exits; the stop still works")

    @staticmethod
    def _target_for(signal: str) -> str | None:
        return {"BULL": LONG_SYMBOL, "BEAR": SHORT_SYMBOL}.get(signal)

    # --- the rule after a falling day ---

    async def _change_yesterday(self) -> float | None:
        """QQQ's close-to-close change on the session before today; None when IB's daily bars don't
        have both closes (then nothing is bought)."""
        today = now_ny().date()
        if self._fell and self._fell[0] == today:
            return self._fell[1]
        sessions: list[date] = []
        day = today
        while len(sessions) < 2:
            day -= timedelta(days=1)
            if is_trading_day(day):
                sessions.append(day)
        bars = await self.backend.history(MARKET_SYMBOL, "1 day", "10 D", use_rth=True)
        closes = {str(b["date"])[:10]: b["close"] for b in bars if b.get("close")}
        last, before = (closes.get(d.isoformat()) for d in sessions)
        if not last or not before:
            return None
        self._fell = (today, last / before - 1)
        return self._fell[1]

    async def _first_half_hour(self) -> tuple[float, float] | None:
        """SOXL's 9:30 open and its last price before 10:00; None unless both minutes are there."""
        day = now_ny().date().isoformat()
        bars = await self.backend.history(LONG_SYMBOL, BAR_SIZE, BAR_DURATION, use_rth=True)
        at = {str(b["date"])[:16]: b for b in bars}
        first, last = at.get(f"{day} 09:30"), at.get(f"{day} 09:59")
        if not first or not last or not first.get("open") or not last.get("close"):
            return None
        return float(first["open"]), float(last["close"])

    async def _traded_today(self, side: str | None = None) -> bool | None:
        """Whether this algo has bought (``side`` "BOT") or traded at all today, from the day's fills, so a
        restart knows it too; None when they can't be read."""
        now = now_ny()
        if self._bought_on == now.date():
            return True
        execs = await self.backend.executions()
        if execs is None:
            return None
        return bool(fills.traded_today(execs, ORDER_REF, now, side))

    def _say(self, *what: str) -> None:
        """Log a decision once a day, not every 15 seconds."""
        if self._said != (now_ny().date(), what):
            self._said = (now_ny().date(), what)
            log(" ".join(what))

    async def _after_fall(self, holding: Holding | None, session: str) -> None:
        """Sell at the open after a night unless QQQ fell again; buy at 10:00 after a falling day when
        SOXL is above its open. The stops are looked at before this, in every session."""
        if session != "RTH":
            return
        now = now_ny().time()
        if holding:
            if await self._traded_today("BOT") is not False:
                return  # bought today, or the fills are unreadable: asked again next cycle
            change = await self._change_yesterday()
            if change is None and now < SELL_UNKNOWN_AT:
                return
            if change is not None and change < -FALL_PCT and holding.symbol == LONG_SYMBOL:
                self._say(f"[{LONG_SYMBOL}]", f"kept: {MARKET_SYMBOL} fell again ({change:+.2%})")
                return
            await self._exit(holding, "next open", session)
            return
        if not LOOK_AT <= now < LOOK_UNTIL:
            return
        change = await self._change_yesterday()
        if change is None:
            self._say(f"[{LONG_SYMBOL}]", f"{MARKET_SYMBOL}'s closes unreadable: no look yet")
            return
        if change >= -FALL_PCT:
            self._say(
                f"[{LONG_SYMBOL}]", f"no trade today: {MARKET_SYMBOL} {change:+.2%} yesterday"
            )
            return
        prices = await self._first_half_hour()
        if prices is None:
            self._say(f"[{LONG_SYMBOL}]", "first half hour's bars not there: no look yet")
            return
        move = f"{prices[0]:.2f} -> {prices[1]:.2f} by 10:00"
        if prices[1] <= prices[0]:
            self._say(f"[{LONG_SYMBOL}]", f"no trade today: {MARKET_SYMBOL} {change:+.2%}, {move}")
            return
        if await self._traded_today() is not False:
            return  # one trade a day: not again after a stop, nor on top of a fill not shown yet
        self._say(f"[{LONG_SYMBOL}]", f"signal: {MARKET_SYMBOL} {change:+.2%} yesterday, {move}")
        await self._enter(LONG_SYMBOL, session)

    # --- orders ---

    async def _take_over_orders(self, owned: dict[str, dict]) -> None:
        """At a start: what the last run left at IB. Its disaster stop, good till cancelled, goes on
        working and is kept; ``_ensure_disaster_stop`` replaces one that no longer fits, once IB has
        confirmed its cancel. (A start used to cancel it and place a new one: with the order list
        unreadable or the cancel lost both worked, and both selling opens a short.) The algo's other
        orders are cancelled."""
        stops = [
            o
            for o in await self.backend.open_orders_answered()
            if DISASTER_STOP_PCT > 0
            and o.get("symbol") in (LONG_SYMBOL, SHORT_SYMBOL)
            and o.get("orderRef") == ORDER_REF
            and o.get("status") in WORKING_ORDER_STATES
            and str(o.get("orderType")).startswith("STP")
        ]
        if stops:
            stop = max(stops, key=lambda o: o["symbol"] in owned)  # the one of what is held
            self._dstop = {
                "id": stop["orderId"],
                "symbol": stop["symbol"],
                "shares": int(stop["quantity"]),
                "placed": clock.monotonic() - POSITION_LAG_SECONDS,  # no fresh fill to wait for
            }
            log(f"[{stop['symbol']}] disaster stop {stop['orderId']} still working: kept")
        await self._cancel_working_orders(LONG_SYMBOL, SHORT_SYMBOL)

    async def _cancel_working_orders(self, *symbols: str) -> int:
        """Cancel this algo's still-working orders for the given symbols (one placed by hand stays,
        and the disaster stop it keeps). Returns count.

        Used to clear orphaned resting limits (the 06-26 run stacked up to 7
        live SELLs / accumulated to 2-3x the intended notional because unfilled
        DAY limits filled later)."""
        cancelled = 0
        orders = await self.backend.open_orders_answered()
        kept = self._dstop["id"] if self._dstop else None

        def own(o: dict) -> bool:
            ours = o.get("symbol") in symbols and o.get("orderRef") == ORDER_REF
            return ours and o.get("orderId") != kept

        for o in orders:
            if own(o) and o.get("status") in WORKING_ORDER_STATES:
                await self.backend.cancel(o.get("orderId"))
                cancelled += 1
        if cancelled:
            log(f"reconciled {cancelled} stray working order(s) for {','.join(symbols)}")
            for _ in range(
                int(CANCEL_CONFIRM_SECONDS / 0.5)
            ):  # a new stop must not join an old one
                # PendingCancel can still fill: wait for a final state (an unreadable list isn't one)
                orders = await self.backend.open_orders()
                if orders is not None and not any(
                    own(o) and o.get("status") not in DONE_STATES for o in orders
                ):
                    break
                await asyncio.sleep(0.5)
        return cancelled

    @order_work
    async def _trade(
        self,
        symbol: str,
        action: str,
        shares: int,
        session: str,
        quote: dict | None = None,
    ) -> dict | None:
        # Price off the live touch when available: buy crosses the ask, sell
        # crosses the bid. Pricing off a stale "last" left sells resting above
        # the bid for ~10 min on 06-26; crossing the touch makes fills
        # deterministic. Fallback: old last-price +/- slippage buffer.
        quote = quote or await self.backend.quote(symbol)
        bid = quote.get("bid") if quote else None
        ask = quote.get("ask") if quote else None
        if action == "BUY" and ask:
            limit_price = round(ask * (1 + QUOTE_BUFFER_PCT), 2)
        elif action == "SELL" and bid:
            limit_price = round(bid * (1 - QUOTE_BUFFER_PCT), 2)
        else:
            price = await self._price(symbol)
            if price is None:
                log(f"[{symbol}] no price (live+fallback); skip {action}")
                return None
            slip = LIMIT_SLIPPAGE_PCT if action == "BUY" else -LIMIT_SLIPPAGE_PCT
            limit_price = round(price * (1 + slip), 2)
        log(f"[{symbol}] {action} {shares} limit @ {limit_price:.2f} ({session})")
        # fill_limit never leaves a resting orphan: an unfilled remainder is
        # cancelled so it can't fill later and silently accumulate/flip the
        # position.
        return await self.backend.fill_limit(
            symbol, action, shares, limit_price, **order_flags(session)
        )

    # --- disaster stop (resting at IB, optional) ---

    async def _stop_state(self) -> str | None:
        """The disaster stop's IB status, or None when it can't be read."""
        info = await self.backend.order_status(self._dstop["id"]) if self._dstop else None
        return (info or {}).get("status")

    async def _cancel_disaster_stop(self) -> str:
        """Cancel the resting stop and wait until IB confirms it. Returns
        "none" (there was none / it's gone), "filled" (it sold the position
        first) or "working" (the cancel didn't land: don't sell, or two sells
        could go out)."""
        if not self._dstop:
            return "none"
        await self.backend.cancel(self._dstop["id"])
        status = None
        for _ in range(int(CANCEL_CONFIRM_SECONDS / 0.5)):
            status = await self._stop_state()
            if status in DONE_STATES:
                break
            await asyncio.sleep(0.5)
        if status == "Filled":
            log(f"[{self._dstop['symbol']}] disaster stop filled before its cancel")
            self._dstop = None
            return "filled"
        if status in DONE_STATES:
            self._dstop = None
            return "none"
        log(f"[{self._dstop['symbol']}] disaster stop cancel not confirmed ({status}); not selling")
        return "working"

    async def _ensure_disaster_stop(self, holding: Holding | None) -> None:
        """Keep exactly one resting stop for the current holding (off when
        DISASTER_STOP_PCT is 0). A stop that filled is reported here: the
        holding is gone and a cooldown starts."""
        if DISASTER_STOP_PCT <= 0:
            return
        if self._dstop:
            status = await self._stop_state()
            if status == "Filled":
                log(f"[{self._dstop['symbol']}] disaster stop FILLED at IB")
                self._dstop = None
                self._start_cooldown()
                return
            same = holding and (holding.symbol, holding.shares) == (
                self._dstop["symbol"],
                self._dstop["shares"],
            )
            if same and status not in DONE_STATES:
                return  # working, or unreadable for a moment: leave it
            if holding is None and clock.monotonic() - self._dstop["placed"] < POSITION_LAG_SECONDS:
                return  # a fresh fill may not show in the positions yet
            if not same and await self._cancel_disaster_stop() != "none":
                return  # filled or still working: decide on the next cycle
            self._dstop = None
        if not holding or holding.entry_price <= 0:
            return
        price = round(holding.entry_price * (1 - DISASTER_STOP_PCT), 2)
        limit = round(price * (1 - DISASTER_LIMIT_PCT), 2)
        order_id = await self.backend.place_stop(
            holding.symbol, holding.shares, price, tif="GTC", limit_price=limit, outside_rth=True
        )
        if order_id is None:
            log(f"[{holding.symbol}] disaster stop NOT placed; retrying next cycle")
            return
        self._dstop = {
            "id": order_id,
            "symbol": holding.symbol,
            "shares": holding.shares,
            "placed": clock.monotonic(),
        }
        log(
            f"[{holding.symbol}] disaster stop {holding.shares} @ {price:.2f} "
            f"limit {limit:.2f} (GTC, 04:00-20:00)"
        )

    # --- position transitions ---

    async def _enter(self, symbol: str, session: str) -> None:
        if not await self.backend.market_data_live():
            return  # no new positions on delayed/frozen prices
        # Spread gate: a wide book means the round-trip cost dwarfs the
        # edge — don't open a NEW position into it. Exits never gate.
        quote = await self.backend.quote(symbol)
        spread = quote.get("spread_pct") if quote else None
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(
                f"[{symbol}] entry skipped: spread {spread * 100:.2f}% > {MAX_SPREAD_PCT * 100:.2f}%"
            )
            return

        price = (quote or {}).get("ask") or (quote or {}).get("last") or await self._price(symbol)
        if price is None:
            return
        target_shares = int(TARGET_NOTIONAL * await self.backend.size_today() // price)
        if target_shares < 1:
            log(f"[{symbol}] notional too small for 1 share @ {price:.2f}")
            return

        # Hard size cap: only ever top up to the target notional. Reconciling the
        # real position before sizing prevents the runaway accumulation seen on
        # 06-26 (held up to 3x the $1k cap after orphan fills compounded).
        holding = await self._current_holding()
        held = holding.shares if (holding and holding.symbol == symbol) else 0
        shares = target_shares - held
        if shares < 1:
            log(f"[{symbol}] already at target size ({held}/{target_shares}); no add")
            return

        result = await self._trade(symbol, "BUY", shares, session, quote=quote)
        filled = int(result.get("filled", 0)) if result else 0
        if filled <= 0:
            log(f"[{symbol}] entry unfilled; no position")
            return
        fill_price = float(result.get("avgFillPrice") or price)
        self._entry_time = now_ny()
        self._bought_on = self._entry_time.date()
        log(f"[{symbol}] entered {filled} @ {fill_price:.2f}")
        # From the fill, not a positions read: IB's position list lags a fill
        # by a few seconds (seen 2026-11-25), which would leave it uncovered.
        await self._ensure_disaster_stop(Holding(symbol, held + filled, fill_price))

    async def _exit(self, holding: Holding, reason: str, session: str) -> bool:
        """Sell the full real position. Returns True only when flat."""
        state = await self._cancel_disaster_stop()
        if state == "working":
            return False
        if state == "filled":
            self._start_cooldown()
            await self._log_exit(holding, None, "disaster stop")
            return await self._current_holding() is None
        result = await self._trade(holding.symbol, "SELL", holding.shares, session)
        filled = int(result.get("filled", 0)) if result else 0
        if filled < holding.shares:
            log(f"[{holding.symbol}] exit partial/unfilled {filled}/{holding.shares} ({reason})")
            return False
        exit_price = float(result.get("avgFillPrice") or holding.entry_price)
        await self._log_exit(holding, exit_price, reason)
        return True

    async def _log_exit(self, holding: Holding, exit_price: float | None, reason: str) -> None:
        """The exit line: price and ``pnl=`` (read by pnl_check) from the closing fills, ``pnl``
        = IB's realized P&L after both commissions. Until they report it, an estimate (``est.``)
        from the position's average cost, which IB books with the entry commission in it: neither
        gross nor net (until 12-07 every exit line read $1 under gross). A disaster stop's exit
        (``exit_price`` None) was not logged at all before."""
        since = self._entry_time or now_ny() - timedelta(days=1)
        net = price = None
        for attempt in range(EXIT_PNL_READS):
            execs = await self.backend.executions() or []
            args = (execs, holding.symbol, ORDER_REF, "SLD", holding.shares, since)
            net, price = fills.exit_realized(*args), fills.exit_fill(*args)
            if net is not None or price is None or attempt == EXIT_PNL_READS - 1:
                break  # waits only while a closing fill is in and its commission report isn't
            await asyncio.sleep(1.0)
        exit_price = price or exit_price or holding.entry_price
        if net is not None:
            how = f"pnl={net:+.2f} net"
        else:
            how = f"pnl={(exit_price - holding.entry_price) * holding.shares:+.2f} est."
        log(f"[{holding.symbol}] exited @ {exit_price:.2f} {how} ({reason})")

    async def _stop_breached(self, holding: Holding) -> bool:
        if not await self.backend.market_data_live():
            return False  # stale prices: hold, decide nothing until live again
        price = await self._price(holding.symbol)
        if price is None:
            # Fail-safe: never silently treat "unknown price" as "stop OK".
            # _price already falls back to last bar / last good price, so this
            # only fires when we have truly never seen a price for the symbol.
            log(
                f"[{holding.symbol}] WARNING: no price (live+fallback); stop "
                f"UNVERIFIABLE — position currently unprotected"
            )
            return False
        return price <= holding.entry_price * (1 - STOP_LOSS_PCT)

    # --- cooldown ---

    def _in_cooldown(self) -> bool:
        return self._cooldown_until is not None and now_ny() < self._cooldown_until

    def _start_cooldown(self) -> None:
        self._cooldown_until = now_ny() + timedelta(minutes=COOLDOWN_MINUTES)
        log(f"cooldown until {self._cooldown_until.strftime('%H:%M:%S')} ({COOLDOWN_MINUTES}m)")

    # --- main loop ---

    def _confirm_target(self, target: str | None) -> bool:
        """Debounce regime switches: target must persist SIGNAL_CONFIRM_CYCLES."""
        if target == self._pending_target:
            self._pending_count += 1
        else:
            self._pending_target = target
            self._pending_count = 1
        return self._pending_count >= SIGNAL_CONFIRM_CYCLES

    async def _cycle(self) -> None:
        session = market_session(now_ny())
        if session == "CLOSED":
            return

        holding = await self._current_holding()
        if holding and self._entry_time is None:
            # Adopted an existing position (e.g. restart): age it from now.
            self._entry_time = now_ny()
        if not holding:
            self._entry_time = None

        await self._ensure_disaster_stop(holding)
        # Software stop first — protects in every session (no native stops outside RTH).
        if holding and await self._stop_breached(holding):
            await self._exit(holding, "stop", session)
            self._pending_target = None
            self._pending_count = 0
            self._start_cooldown()
            return

        if RULE == "after_fall":
            await self._after_fall(holding, session)
            return

        signal = await self._signal(holding.symbol if holding else None)
        if signal is None:
            self._pending_target, self._pending_count = None, 0  # confirm afresh later
            return
        target = self._target_for(signal)
        current = holding.symbol if holding else None
        if current == target:
            return
        if not self._confirm_target(target):
            return

        # Minimum hold: don't churn a fresh position on a regime wobble. The
        # stop-loss above is exempt — this only defers regime-flip exits.
        if holding and self._entry_time is not None:
            age_min = (now_ny() - self._entry_time).total_seconds() / 60.0
            if age_min < MIN_HOLD_MINUTES:
                log(
                    f"[{holding.symbol}] regime->{'flat' if target is None else target} "
                    f"deferred: held {age_min:.1f}m < min {MIN_HOLD_MINUTES}m"
                )
                return

        if holding and not await self._exit(holding, "regime-flip", session):
            # Exit didn't fully fill; stay put rather than flip while still
            # holding. The unfilled remainder was already cancelled in _trade.
            return
        # Re-enter only if we're flat and not cooling down after a recent stop.
        if target and not await self._current_holding():
            if self._in_cooldown():
                log(f"[{target}] entry suppressed (cooldown)")
                return
            await self._enter(target, session)

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        """A flatten that couldn't close: the holding gets a GTC stop-limit that IB works
        04:00-20:00, at the disaster stop's level, or the software stop's when the
        disaster stop is off: the process is exiting, so its software stop goes with it."""
        out: dict[str, str | None] = {}
        holding = await self._current_holding()
        for symbol, shares in held.items():
            if holding is None or holding.symbol != symbol or shares <= 0:
                out[symbol] = None
                continue
            pct = DISASTER_STOP_PCT if DISASTER_STOP_PCT > 0 else STOP_LOSS_PCT
            level = round(holding.entry_price * (1 - pct), 2)
            out[symbol] = await self.backend.protect(
                symbol,
                int(shares),
                level,
                "SELL",
                tif="GTC",
                limit_price=round(level * (1 - DISASTER_LIMIT_PCT), 2),
                outside_rth=True,
            )
        return out

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        try:
            holding = await self._current_holding()
        except HoldingUnknown:
            return  # run_algo asks again while anything may be held
        if holding:
            await self._exit(holding, "flatten", market_session(now_ny()))

    async def run(self) -> None:
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | rule={RULE} pair={LONG_SYMBOL}/{SHORT_SYMBOL} "
            f"notional={TARGET_NOTIONAL} stop={STOP_LOSS_PCT * 100:.1f}% cooldown={COOLDOWN_MINUTES}m "
            f"disaster stop={f'{DISASTER_STOP_PCT * 100:.1f}% (limit -{DISASTER_LIMIT_PCT * 100:.0f}%)' if DISASTER_STOP_PCT > 0 else 'off'}"
        )
        await self._take_over_orders(await self.backend.owned_positions_answered())
        while self._running:
            try:
                await self._cycle()
            except HoldingUnknown:
                pass  # nothing is decided; the client logged the failed read
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    run_algo(SoxlSoxsMomentumAlgo(), log)


if __name__ == "__main__":
    main()
