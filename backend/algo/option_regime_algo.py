"""Regime-driven defined-risk options algo.

Trades one option structure per underlying, chosen from that underlying's
trend and volatility regime by the backend's playbook (``/options/regime``):
cheap premium is bought, rich premium sold, and the trend picks the side —
bull put / bear call credit spreads and iron condors when premium is rich,
debit verticals and long options when it is cheap. Every position has a
known maximum loss before it is opened and is sized from it.

Universe: liquid index / macro ETFs (``OPT_SYMBOLS``, default SPY, QQQ, IWM,
GLD, TLT) — penny-wide option markets, and no single-stock earnings gaps,
which the regime read cannot see coming.

Entry (RTH, 10:00 until 30 min before the close, one new trade per cycle):
  * the regime's recommended strategy, or its first alternative, that is in
    the allowed set (no calendars, no stock-backed strategies, no naked
    short options)
  * built and priced by the backend, then sized by risk: as many units as
    fit ``OPT_RISK_PER_TRADE`` of max loss. When one unit of the
    delta-picked structure risks more than the budget (on a $600 ETF the
    0.30 / 0.15-delta strikes are $15 apart), the spread is narrowed — the
    further out-of-the-money leg moves toward the other — to the widest
    version that fits; a single long option that doesn't fit gives way to
    the playbook's next strategy
  * gates: live market data and live option quotes, no preview warnings
    (wide markets, estimated greeks, near expiry), a defined max loss,
    crossing cost (mid -> natural) at most 15% of the premium, a minimum
    reward-to-risk, and round-trip fees a small share of the profit target
  * portfolio caps: one trade per underlying, ``OPT_MAX_OPEN`` trades,
    ``OPT_MAX_TOTAL_RISK`` of summed max loss, ``OPT_MAX_NEW_PER_DAY`` new
    trades a day, none after the daily loss limit, no re-entry on an
    underlying the day its trade was closed, and never on an underlying that
    already has option positions the algo doesn't own

Execution: all legs go out as ONE limit order (a combo), so a spread can
never be half-filled into a naked leg. The limit starts a quarter of the way
from the mid to the natural price; an order still working after
``ORDER_TIMEOUT`` is cancelled and the next attempt re-prices from fresh
quotes with a bigger concession. Orders never rest unattended.

Exits (checked every cycle while market data is live):
  * profit target: 50% of the max profit (long options: +100% of the debit)
  * stop: a loss of 50% of the max loss, on two consecutive marks (one bad
    quote must not stop a trade out)
  * time: ``OPT_EXIT_DTE`` days before the front expiry (gamma and
    assignment risk grow fastest in the last days)
  * regime flip: the trend turned against the trade's bias (a bullish spread
    in a downtrend; an iron condor in a strong trend)
Closes send the reversed legs as one order, conceding more on each retry —
stops start halfway to the natural price and go to it.

State: the algo keeps its own trade book (``logs/option_regime.trades.json``)
— legs, quantity, entry price, risk, working order — written on every
change, so a restart resumes exactly where it stopped. Every cycle the book
is reconciled against the broker's option positions: a trade whose legs are
gone (closed by hand, exercised, expired) is dropped; one that lost a leg is
unwound leg by leg, short legs first, rather than left lopsided. The share
ownership ledger is not used: it is keyed by stock symbol.

This process does NOT open its own IBKR connection. It drives the
always-running FastAPI backend (which holds the single IB session) over HTTP.

Run (backend must be up):
    python backend/algo/option_regime_algo.py
"""

import asyncio
import json
import math
import os
import time as clock
from dataclasses import asdict, dataclass
from datetime import date, datetime, time

from utils import (
    BACKEND_URL,
    BackendClient,
    close_shifted,
    is_rth,
    make_logger,
    now_ny,
    run_algo,
    run_logger,
)

KEY = "option_regime"

SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get("OPT_SYMBOLS", "SPY,QQQ,IWM,GLD,TLT").split(",")
    if s.strip()
]

# Cadence / session
CYCLE_SECONDS = 60
ENTRY_START = time(10, 0)  # after the opening auction's wide option markets
ENTRY_END = time(15, 30)  # close-anchored: shifts on early closes
RETRY_MINUTES = 30  # after a skipped / failed entry, leave the symbol alone this long

# Risk
RISK_PER_TRADE = float(os.environ.get("OPT_RISK_PER_TRADE", "300"))  # max loss per trade, $
MAX_TOTAL_RISK = float(os.environ.get("OPT_MAX_TOTAL_RISK", "1200"))  # summed max loss, $
MAX_OPEN = int(os.environ.get("OPT_MAX_OPEN", "4"))
MAX_NEW_PER_DAY = int(os.environ.get("OPT_MAX_NEW_PER_DAY", "2"))
MAX_CONTRACTS = int(os.environ.get("OPT_MAX_CONTRACTS", "5"))  # units per trade
DAILY_LOSS_LIMIT = float(os.environ.get("OPT_DAILY_LOSS_LIMIT", "300"))

# Strategy selection. Calendars need two expiries managed, the stock-backed
# strategies need shares, and a cash-secured put's loss is the whole strike.
ALLOWED = {
    s.strip()
    for s in os.environ.get(
        "OPT_STRATEGIES",
        "bull_put_spread,bear_call_spread,bull_call_spread,bear_put_spread,iron_condor,"
        "long_call,long_put,long_straddle,long_strangle",
    ).split(",")
    if s.strip()
}
# Max profit / max loss floor. A credit spread paying under a fifth of its
# risk needs a very high hit rate; a debit vertical should at least pay
# two-thirds of what it costs.
MIN_REWARD_RISK = {"credit": 0.20, "debit": 0.65}
MAX_CROSSING_COST = 0.15  # (natural - mid) / |mid|: what crossing the spread costs
FEE_PER_CONTRACT = 0.65  # per contract per side
MAX_FEE_SHARE = 0.15  # round-trip fees / profit target
NARROW_TRIES = 6  # narrower versions priced when one unit is over budget

# Exits
PROFIT_TARGET = 0.5  # of max profit
LONG_PREMIUM_TARGET = 1.0  # uncapped long options: +100% of the debit
STOP_FRACTION = 0.5  # of max loss
STOP_CONFIRM = 2  # consecutive marks beyond the stop: one bad quote must not stop a trade
EXIT_DTE = int(os.environ.get("OPT_EXIT_DTE", "10"))

# Execution: how far from the mid toward the natural price each attempt goes.
ORDER_TIMEOUT = 120.0  # cancel a working order after this long
ENTRY_CONCESSIONS = (0.25, 0.5)
EXIT_CONCESSIONS = (0.25, 0.5, 1.0)
STOP_CONCESSIONS = (0.5, 1.0)
MIN_TICK = 0.01
SETTLE_SECONDS = 90.0  # a fresh fill may not show in /options/positions yet
FLATTEN_WAIT_SECONDS = 60.0

DONE = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}
# Trends that contradict a trade's bias.
ADVERSE = {
    "bullish": {"downtrend", "strong_downtrend"},
    "bearish": {"uptrend", "strong_uptrend"},
    "neutral": {"strong_uptrend", "strong_downtrend"},
    "volatile": set(),
}

# Dated lines: it decides about the same minute each day, so a time-only stamp wouldn't wrap
# between days and scripts/pnl_check.py would read one day's lines as the next's (12-09 -> 12-10).
log = make_logger(KEY, time_fmt="%m-%d %H:%M:%S")


def days_to(expiry: str, today: date) -> int:
    return (date(int(expiry[:4]), int(expiry[4:6]), int(expiry[6:8])) - today).days


def reversed_legs(legs: list[dict]) -> list[dict]:
    """The legs that close a position: every BUY becomes a SELL and back."""
    return [{**leg, "action": "SELL" if leg["action"] == "BUY" else "BUY"} for leg in legs]


def order_legs(legs: list[dict]) -> list[dict]:
    """Just the fields the order endpoints take."""
    return [{k: leg[k] for k in ("expiry", "strike", "right", "action", "ratio")} for leg in legs]


def net_prices(quoted: list[dict], legs: list[dict]) -> tuple[float, float] | None:
    """Signed (mid, natural) net premium per share of ``legs`` (+ debit,
    - credit) from quoted rows of the same contracts; None without a
    two-sided quote on every leg. ``natural`` is what crossing every spread
    costs: buys at the ask, sells at the bid."""
    by_contract = {(q["expiry"], q["strike"], q["right"]): q for q in quoted}
    mid = natural = 0.0
    for leg in legs:
        q = by_contract.get((leg["expiry"], leg["strike"], leg["right"]))
        if not q or q.get("bid") is None or not q.get("ask"):
            return None
        sign = (1 if leg["action"] == "BUY" else -1) * leg["ratio"]
        mid += sign * (q["bid"] + q["ask"]) / 2
        natural += sign * (q["ask"] if leg["action"] == "BUY" else q["bid"])
    return mid, natural


def limit_between(mid: float, natural: float, concession: float) -> float:
    """A net limit ``concession`` of the way from the mid to the natural
    price, never exactly zero (the backend needs a signed price: closing a
    worthless spread pays one tick)."""
    price = round(mid + concession * (natural - mid), 2)
    return price if abs(price) >= MIN_TICK else MIN_TICK


@dataclass
class Trade:
    symbol: str
    strategy: str
    bias: str
    legs: list[dict]  # expiry / strike / right / action / ratio / conId, as opened
    quantity: int
    multiplier: float
    entry_net: float  # signed premium per share: + debit paid, - credit received
    max_loss: float  # $ per unit
    max_profit: float | None  # $ per unit; None = uncapped
    trend: str
    volatility: str
    status: str = "entering"  # entering -> open -> closing
    opened: str = ""  # ISO time of the entry fill
    order_id: int | None = None
    order_limit: float | None = None
    order_at: float = 0.0  # epoch seconds the working order was placed
    attempts: int = 0  # close attempts so far (escalates the concession)
    exit_reason: str | None = None
    filled_at: float = 0.0  # epoch seconds of the entry fill
    banked: float = 0.0  # $ realized by partial closes
    stop_hits: int = 0  # consecutive marks beyond the stop

    @property
    def target(self) -> float:
        """$ profit per unit that takes the trade off."""
        if self.max_profit is not None:
            return PROFIT_TARGET * self.max_profit
        return LONG_PREMIUM_TARGET * abs(self.entry_net) * self.multiplier

    @property
    def stop(self) -> float:
        """$ loss per unit that stops the trade out."""
        return STOP_FRACTION * self.max_loss

    @property
    def contracts(self) -> int:
        return self.quantity * sum(leg["ratio"] for leg in self.legs)

    def describe(self) -> str:
        strikes = "/".join(f"{leg['strike']:g}{leg['right']}" for leg in self.legs)
        return f"{self.strategy} {strikes} {self.legs[0]['expiry']} x{self.quantity}"


class TradeBook:
    """The algo's trades and today's counters, persisted on every change so a
    restart resumes them (``logs/option_regime.trades.json``)."""

    def __init__(self) -> None:
        self.path = os.path.join(run_logger.LOG_DIR, f"{KEY}.trades.json")
        self.trades: list[Trade] = []
        self.day = ""
        self.realized = 0.0  # $ closed today, after estimated fees
        self.entries = 0  # trades opened today
        self.closed: list[str] = []  # symbols closed today: no re-entry until tomorrow
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path) as f:
                data = json.load(f)
        except OSError, ValueError:
            return
        names = Trade.__dataclass_fields__
        self.trades = [
            Trade(**{k: v for k, v in t.items() if k in names}) for t in data.get("trades", [])
        ]
        self.day = data.get("day", "")
        self.realized = float(data.get("realized") or 0.0)
        self.entries = int(data.get("entries") or 0)
        self.closed = list(data.get("closed") or [])

    def save(self) -> None:
        payload = {
            "day": self.day,
            "realized": round(self.realized, 2),
            "entries": self.entries,
            "closed": self.closed,
            "trades": [asdict(t) for t in self.trades],
        }
        run_logger.write_atomic(self.path, json.dumps(payload, indent=1))

    def roll_day(self, today: str) -> None:
        if self.day != today:
            self.day, self.realized, self.entries, self.closed = today, 0.0, 0, []
            self.save()

    def for_symbol(self, symbol: str) -> Trade | None:
        return next((t for t in self.trades if t.symbol == symbol), None)

    def committed(self) -> float:
        """$ of max loss the open and entering trades put at risk."""
        return sum(t.max_loss * t.quantity for t in self.trades)


class OptionRegimeAlgo:
    def __init__(self) -> None:
        # Tagged algo:option_regime, but no share ledger: see the module doc.
        self.backend = BackendClient(log=log, owner=KEY, ledger=False)
        self.book = TradeBook()
        self._retry_at: dict[str, float] = {}  # symbol -> epoch it may be tried again
        self._attempts: dict[tuple[str, str], int] = {}  # (day, symbol) -> entry orders sent
        self._noted: dict[str, float] = {}
        self._narrow_note = ""  # why the last _narrow found nothing (for the skip line)
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    def _note(self, key: str, msg: str, every: float = 1800.0) -> None:
        """Log ``msg`` at most once per ``every`` seconds per key: the same
        skip reason every minute would bury the log."""
        now = clock.time()
        if now - self._noted.get(key, 0.0) >= every:
            self._noted[key] = now
            log(msg)

    # --- order progress ---

    async def _sync_orders(self, held: list[dict] | None) -> None:
        """Advance trades with a working entry or close order: fills, partial
        fills, timeouts."""
        for trade in list(self.book.trades):
            if trade.order_id is None:
                continue
            info = await self.backend.order_status(trade.order_id)
            age = clock.time() - trade.order_at
            if info is None:
                # Unknown to the backend (it restarted since): after the
                # timeout, what the broker holds says whether it filled.
                if age >= ORDER_TIMEOUT and held is not None:
                    self._resolve_unknown_order(trade, held)
                continue
            filled = int(info.get("filled") or 0)
            if info.get("status") in DONE:
                price = self._fill_price(trade, info)
                if trade.status == "entering":
                    self._entry_done(trade, filled, price)
                else:
                    self._close_done(trade, filled, price)
            elif age >= ORDER_TIMEOUT:
                log(
                    f"[{trade.symbol}] order #{trade.order_id} unfilled after {age:.0f}s "
                    f"({filled}/{trade.quantity}); cancelling"
                )
                await self.backend.cancel(trade.order_id)  # resolved next cycle

    @staticmethod
    def _fill_price(trade: Trade, info: dict) -> float:
        """Signed net fill per share. IB reports a combo's average as its net
        price; the limit gives the sign (and the value if no average yet)."""
        avg = abs(float(info.get("avgFillPrice") or 0.0))
        limit = trade.order_limit or 0.0
        return math.copysign(avg, limit) if avg and limit else limit

    def _entry_done(self, trade: Trade, filled: int, price: float) -> None:
        trade.order_id = None
        if filled <= 0:
            log(f"[{trade.symbol}] entry did not fill: {trade.describe()} dropped")
            self.book.trades.remove(trade)
            self._retry_at[trade.symbol] = clock.time() + RETRY_MINUTES * 60
            self.book.save()
            return
        if filled < trade.quantity:
            log(f"[{trade.symbol}] partial fill {filled}/{trade.quantity}; keeping {filled}")
            trade.quantity = filled
        # The real price moves the risk the mid-priced preview quoted.
        trade.max_loss += (price - trade.entry_net) * trade.multiplier
        if trade.max_profit is not None:
            trade.max_profit -= (price - trade.entry_net) * trade.multiplier
        trade.entry_net = price
        trade.status, trade.filled_at = "open", clock.time()
        trade.opened = now_ny().isoformat(timespec="seconds")
        self.book.entries += 1
        self._attempts.pop((self.book.day, trade.symbol), None)
        self.book.save()
        kind = "debit" if price > 0 else "credit"
        log(
            f"[{trade.symbol}] entered {trade.describe()} @ {abs(price):.2f} {kind} | "
            f"max loss ${trade.max_loss * trade.quantity:,.0f} "
            f"target +${trade.target * trade.quantity:,.0f} "
            f"stop -${trade.stop * trade.quantity:,.0f} | {trade.trend}, {trade.volatility} vol"
        )

    def _close_done(self, trade: Trade, filled: int, price: float) -> None:
        trade.order_id = None
        if filled <= 0:
            trade.status = "open"  # re-evaluated next cycle, with a bigger concession
            self.book.save()
            return
        units = min(filled, trade.quantity)
        pnl = -(trade.entry_net + price) * trade.multiplier * units
        pnl -= 2 * FEE_PER_CONTRACT * units * sum(leg["ratio"] for leg in trade.legs)
        self.book.realized += pnl
        if units < trade.quantity:
            trade.quantity -= units
            trade.banked += pnl
            trade.status = "open"
            self.book.save()
            log(
                f"[{trade.symbol}] exited {units} of {units + trade.quantity} units "
                f"@ {abs(price):.2f} | pnl={pnl:+.2f}; closing the rest"
            )
            return
        self._finish(trade, trade.exit_reason or "closed", price, pnl + trade.banked, last=pnl)

    def _finish(
        self,
        trade: Trade,
        reason: str,
        exit_net: float | None,
        pnl: float | None,
        last: float | None = None,
    ) -> None:
        """Remove a finished trade from the book and journal it. ``pnl`` is
        the whole trade's; ``last`` the final fill's when earlier partial
        closes were already logged (the dashboard sums logged ``pnl=``)."""
        if trade in self.book.trades:
            self.book.trades.remove(trade)
        if trade.symbol not in self.book.closed:
            self.book.closed.append(trade.symbol)
        self.book.save()
        risk = trade.max_loss * trade.quantity
        held_days = None
        if trade.opened:
            held_days = (now_ny() - datetime.fromisoformat(trade.opened)).days
        if pnl is None:
            log(f"[{trade.symbol}] closed {trade.describe()}: {reason} (P&L not known)")
        elif last is not None and abs(last - pnl) > 0.005:
            log(
                f"[{trade.symbol}] exited {trade.describe()}: {reason} | pnl={last:+.2f} "
                f"(trade total {pnl:+.2f})"
            )
        else:
            log(f"[{trade.symbol}] exited {trade.describe()}: {reason} | pnl={pnl:+.2f}")
        run_logger.append_journal(
            KEY,
            {
                "closed": now_ny().isoformat(timespec="seconds"),
                "symbol": trade.symbol,
                "strategy": trade.strategy,
                "legs": " ".join(
                    f"{leg['action'][0]}{leg['strike']:g}{leg['right']}" for leg in trade.legs
                ),
                "expiry": trade.legs[0]["expiry"],
                "quantity": trade.quantity,
                "trend": trade.trend,
                "volatility": trade.volatility,
                "opened": trade.opened,
                "days_held": held_days,
                "entry_net": round(trade.entry_net, 4),
                "exit_net": None if exit_net is None else round(exit_net, 4),
                "max_loss": round(risk, 2),
                "pnl": None if pnl is None else round(pnl, 2),
                "r_multiple": None if pnl is None or not risk else round(pnl / risk, 3),
                "exit_reason": reason,
            },
        )

    def _resolve_unknown_order(self, trade: Trade, held: list[dict]) -> None:
        units = self._units_held(trade, held)
        trade.order_id = None
        if trade.status == "entering":
            # Nothing held: it never filled. Otherwise adopt what did.
            self._entry_done(trade, units, trade.order_limit or trade.entry_net)
        elif units <= 0:
            self._finish(trade, trade.exit_reason or "closed", trade.order_limit, None)
        else:
            trade.status = "open"
            self.book.save()

    # --- broker reconciliation ---

    @staticmethod
    def _units_held(trade: Trade, held: list[dict]) -> int:
        """Whole units of the trade's structure the broker still holds: the
        smallest leg decides (a leg on the wrong side counts as none)."""
        by_con: dict[int, float] = {}
        for p in held:
            by_con[p["conId"]] = by_con.get(p["conId"], 0.0) + (p.get("position") or 0.0)
        units = trade.quantity
        for leg in trade.legs:
            qty = by_con.get(leg["conId"], 0.0)
            if (qty > 0) != (leg["action"] == "BUY"):
                return 0
            units = min(units, int(abs(qty) // leg["ratio"]))
        return units

    async def _reconcile(self, held: list[dict]) -> None:
        """Bring open trades in line with what the broker holds: positions
        can vanish (closed by hand, exercised, assigned, expired) or lose a
        leg. Trades with a working order, or filled moments ago, are left to
        settle."""
        now = clock.time()
        by_con = {p["conId"]: p for p in held}
        for trade in list(self.book.trades):
            if trade.status != "open" or now - trade.filled_at < SETTLE_SECONDS:
                continue
            units = self._units_held(trade, held)
            if units >= trade.quantity:
                continue
            remaining = [
                leg for leg in trade.legs if (by_con.get(leg["conId"]) or {}).get("position")
            ]
            if not remaining:
                self._finish(trade, "gone at the broker (closed outside the algo)", None, None)
            elif units >= 1:
                log(
                    f"[{trade.symbol}] broker holds {units} of {trade.quantity} units of "
                    f"{trade.describe()}; managing {units}"
                )
                trade.quantity = units
                self.book.save()
            else:
                await self._unwind_broken(trade, remaining)

    async def _unwind_broken(self, trade: Trade, remaining: list[dict]) -> None:
        """The structure lost a leg, so its risk is no longer what was sized:
        close what is left, short legs first (a lone short is the dangerous
        half)."""
        log(
            f"[{trade.symbol}] error: {trade.describe()} is missing legs at the broker; "
            f"closing the {len(remaining)} left"
        )
        failed = False
        for leg in sorted(remaining, key=lambda leg: leg["action"] != "SELL"):
            _, err = await self.backend.close_option(leg["conId"])
            if err:
                failed = True
                log(f"[{trade.symbol}] error closing {leg['strike']:g}{leg['right']}: {err}")
        if not failed:
            self._finish(trade, "unwound: legs missing at the broker", None, None)

    # --- exits ---

    async def _manage(self, trade: Trade) -> None:
        priced, err = await self.backend.option_price_legs(
            trade.symbol, order_legs(trade.legs), trade.quantity
        )
        prices = net_prices(priced["legs"], trade.legs) if priced else None
        if prices is None:
            self._note(
                f"mark:{trade.symbol}",
                f"[{trade.symbol}] no two-sided quotes to mark {trade.describe()}"
                + (f": {err}" if err else ""),
            )
            return
        if not priced.get("live"):
            return  # never act on delayed option quotes
        mid, _ = prices
        pnl = (mid - trade.entry_net) * trade.multiplier  # $ per unit at the mid
        reason = await self._exit_reason(trade, pnl)
        if reason:
            await self._close(trade, reason, priced["legs"], pnl)

    async def _exit_reason(self, trade: Trade, pnl: float) -> str | None:
        if trade.exit_reason:
            return trade.exit_reason  # a close already under way: finish it
        if pnl >= trade.target:
            return f"profit target (+${pnl:.0f} of +${trade.target:.0f} per unit)"
        hits = trade.stop_hits + 1 if pnl <= -trade.stop else 0
        if hits != trade.stop_hits:
            trade.stop_hits = hits
            self.book.save()
        if hits >= STOP_CONFIRM:
            return f"stop (-${-pnl:.0f} of ${trade.max_loss:.0f} max loss per unit)"
        dte = min(days_to(leg["expiry"], now_ny().date()) for leg in trade.legs)
        if dte <= EXIT_DTE:
            return f"time exit ({dte} days to expiry)"
        regime, _ = await self.backend.option_regime(trade.symbol)
        if regime and regime["trend"] in ADVERSE.get(trade.bias, set()):
            return f"regime flip ({trade.bias} trade, now {regime['trend'].replace('_', ' ')})"
        return None

    async def _close(
        self, trade: Trade, reason: str, quoted: list[dict], pnl: float | None, concession=None
    ) -> bool:
        legs = reversed_legs(trade.legs)
        prices = net_prices(quoted, legs)
        if prices is None:
            return False
        if concession is None:
            ladder = STOP_CONCESSIONS if reason.startswith("stop") else EXIT_CONCESSIONS
            concession = ladder[min(trade.attempts, len(ladder) - 1)]
        limit = limit_between(*prices, concession)
        result, err = await self.backend.option_order(
            trade.symbol, order_legs(legs), trade.quantity, limit
        )
        trade.exit_reason = reason
        trade.attempts += 1
        if err or not result:
            log(f"[{trade.symbol}] error: close order failed ({reason}): {err}")
            self.book.save()
            return False
        trade.status, trade.order_id = "closing", result["orderId"]
        trade.order_limit, trade.order_at = result.get("limitPrice", limit), clock.time()
        self.book.save()
        kind = "debit" if trade.order_limit > 0 else "credit"
        sign = "-" if pnl is not None and pnl < 0 else "+"
        at_mid = "" if pnl is None else f", {sign}${abs(pnl):.0f} per unit at the mid"
        log(
            f"[{trade.symbol}] closing {trade.describe()}: {reason}{at_mid} | "
            f"limit {abs(trade.order_limit):.2f} {kind} (#{trade.order_id})"
        )
        return True

    # --- entries ---

    def _in_entry_window(self) -> bool:
        now = now_ny()
        return ENTRY_START <= now.time() < close_shifted(ENTRY_END, now)

    def _entry_block(self) -> str | None:
        """Why no new trade may be opened right now (None = may)."""
        if self.book.realized <= -DAILY_LOSS_LIMIT:
            return f"daily loss limit hit (${self.book.realized:+.0f}): no new trades today"
        entering = sum(t.status == "entering" for t in self.book.trades)
        if self.book.entries + entering >= MAX_NEW_PER_DAY:
            return f"{self.book.entries + entering} new trades today: daily cap reached"
        if len(self.book.trades) >= MAX_OPEN:
            return f"{len(self.book.trades)} trades open: cap reached"
        if MAX_TOTAL_RISK - self.book.committed() < min(RISK_PER_TRADE, 50.0):
            return f"${self.book.committed():,.0f} at risk: total risk cap reached"
        return None

    @staticmethod
    def _acceptable(priced: dict) -> tuple[bool, str]:
        """Entry gates on a priced strategy."""
        if not priced.get("live"):
            return False, "option quotes not live"
        if priced.get("warnings"):
            return False, priced["warnings"][0]
        risk = priced.get("risk")
        if not risk or risk.get("max_loss") is None:
            return False, "no defined max loss"
        mid, natural = priced.get("net_mid"), priced.get("net_natural")
        if mid is None or natural is None or abs(mid) < MIN_TICK:
            return False, "no two-sided quotes on every leg"
        crossing = abs(natural - mid) / abs(mid)
        if crossing > MAX_CROSSING_COST:
            return False, f"crossing the spread costs {crossing:.0%} of the premium"
        max_profit = risk.get("max_profit")
        if max_profit is not None:
            floor = MIN_REWARD_RISK["credit" if mid < 0 else "debit"]
            ratio = max_profit / risk["max_loss"]
            if ratio < floor:
                return False, f"reward:risk {ratio:.2f} below {floor:.2f}"
        mult = priced.get("multiplier") or 100.0
        target = (
            PROFIT_TARGET * max_profit
            if max_profit is not None
            else LONG_PREMIUM_TARGET * abs(mid) * mult
        )
        fees = 2 * FEE_PER_CONTRACT * sum(leg["ratio"] for leg in priced["legs"])
        if target <= 0 or fees / target > MAX_FEE_SHARE:
            return False, f"fees ${fees:.2f} are too large a share of the ${target:.0f} target"
        return True, ""

    async def _scan_entries(self, held: list[dict]) -> None:
        block = self._entry_block()
        if block:
            self._note("block", block, every=3600.0)
            return
        foreign = {p["symbol"] for p in held if p.get("position")}
        now = clock.time()
        for symbol in SYMBOLS:
            if self.book.for_symbol(symbol) or now < self._retry_at.get(symbol, 0.0):
                continue
            if symbol in self.book.closed:
                continue  # closed today: whatever closed it, don't chase it back in
            if symbol in foreign:
                # Someone else's options on this underlying: stay out of their way.
                self._skip(symbol, "has option positions this algo doesn't own")
                continue
            if await self._try_entry(symbol):
                return  # one new trade per cycle

    def _skip(self, symbol: str, why: str) -> None:
        self._retry_at[symbol] = clock.time() + RETRY_MINUTES * 60
        self._note(f"skip:{symbol}:{why}", f"[{symbol}] skip: {why}", every=3 * 3600.0)

    async def _narrow(self, symbol: str, priced: dict, budget: float) -> dict | None:
        """The widest narrower version of a spread whose one-unit max loss
        fits ``budget``: in every vertical pair (a call or put bought and
        another sold, same expiry) the leg further out of the money moves
        toward the other along the listed strikes. That cuts a credit
        spread's width and a debit spread's cost alike."""
        legs = priced["legs"]
        self._narrow_note = "nothing to narrow (no vertical pair)"
        pairs = []  # (anchor index, moving index)
        for i, a in enumerate(legs):
            for j in range(i + 1, len(legs)):
                b = legs[j]
                if (a["right"], a["expiry"]) == (b["right"], b["expiry"]) and (
                    a["action"] != b["action"]
                ):
                    far = j if abs(a.get("delta") or 0) >= abs(b.get("delta") or 0) else i
                    pairs.append((i + j - far, far))
        if not pairs:
            return None
        # Each moving leg steps along its own expiration's strikes: the chain's union
        # mixes in weeklies' $1 strikes a monthly doesn't list (QQQ 2026-11-30: a Jan
        # 680/679 put spread can't be priced; 680/675, $280, fits $300 but was never tried).
        grids: dict[str, list[float]] = {}
        for expiry in {legs[m]["expiry"] for _, m in pairs}:
            chain, err = await self.backend.option_chain(symbol, expiry)
            if not chain:
                self._narrow_note = f"no strikes for {expiry} ({err})"
                return None
            grids[expiry] = chain["strikes"]
        # Per pair: {width: strike} for its moving leg, current strike included.
        widths = []
        for anchor, moving in pairs:
            at, now = legs[anchor]["strike"], legs[moving]["strike"]
            lo, hi = sorted((at, now))
            listed = grids[legs[moving]["expiry"]]
            widths.append({abs(k - at): k for k in [*listed, now] if lo <= k <= hi and k != at})
        current = max(abs(legs[m]["strike"] - legs[a]["strike"]) for a, m in pairs)
        # Common target widths, widest first: every pair takes its widest
        # strike within the target, so a condor's wings shrink together.
        targets = sorted({w for by in widths for w in by if w < current}, reverse=True)
        if len(targets) > NARROW_TRIES:
            last = len(targets) - 1
            targets = [targets[round(i * last / (NARROW_TRIES - 1))] for i in range(NARROW_TRIES)]
        tried: list[str] = []  # what each narrower version cost, for the skip line
        for target in targets:
            narrower = order_legs(legs)
            for (_, moving), by in zip(pairs, widths, strict=True):
                fits = [w for w in by if w <= target]
                narrower[moving]["strike"] = by[max(fits) if fits else min(by)]
            fitted, err = await self.backend.option_price_legs(symbol, narrower, 1)
            max_loss = ((fitted or {}).get("risk") or {}).get("max_loss")
            if max_loss is not None and max_loss <= budget:
                return fitted | {"strategy": priced["strategy"], "bias": priced.get("bias")}
            tried.append(
                f"{target:g} wide ${max_loss:,.0f}"
                if max_loss is not None
                else f"{target:g} wide unpriced ({err or 'no max loss'})"
            )
        self._narrow_note = "tried " + "; ".join(tried) if tried else "no narrower width listed"
        return None

    async def _build(self, symbol: str, strategy: str, budget: float) -> tuple[dict | None, str]:
        """One unit of ``strategy`` whose max loss fits ``budget``, priced."""
        priced, err = await self.backend.option_preview(symbol, strategy, quantity=1)
        if not priced:
            return None, str(err)
        per_unit = (priced.get("risk") or {}).get("max_loss")
        if per_unit is None:
            return None, "no defined max loss from current quotes"
        if per_unit > budget:
            priced = await self._narrow(symbol, priced, budget)
            if priced is None:
                return None, (
                    f"one unit risks ${per_unit:,.0f}, over the ${budget:,.0f} budget, "
                    f"and no narrower version fits: {self._narrow_note}"
                )
        return priced, ""

    async def _try_entry(self, symbol: str) -> bool:
        regime, err = await self.backend.option_regime(symbol)
        if not regime:
            self._skip(symbol, f"no regime ({err})")
            return False
        rec = regime["recommendation"]
        candidates = [s for s in [rec["strategy"], *rec["alternatives"]] if s in ALLOWED]
        if not candidates:
            self._skip(symbol, f"regime calls for {rec['strategy']}, which this algo doesn't trade")
            return False
        budget = min(RISK_PER_TRADE, MAX_TOTAL_RISK - self.book.committed())
        priced, why = None, ""
        for strategy in candidates:
            priced, why = await self._build(symbol, strategy, budget)
            if priced:
                ok, why = self._acceptable(priced)
                if ok:
                    break
                priced = None
        if not priced:
            self._skip(symbol, f"{strategy}: {why}")
            return False

        quantity = min(int(budget // max(priced["risk"]["max_loss"], 1.0)), MAX_CONTRACTS)
        mid, natural = priced["net_mid"], priced["net_natural"]
        attempt = self._attempts.get((self.book.day, symbol), 0)
        concession = ENTRY_CONCESSIONS[min(attempt, len(ENTRY_CONCESSIONS) - 1)]
        limit = limit_between(mid, natural, concession)
        legs = [
            {k: leg[k] for k in ("expiry", "strike", "right", "action", "ratio", "conId")}
            for leg in priced["legs"]
        ]
        result, err = await self.backend.option_order(symbol, order_legs(legs), quantity, limit)
        if err or not result:
            self._skip(symbol, f"{strategy}: order refused ({err})")
            return False
        self._attempts[(self.book.day, symbol)] = attempt + 1
        risk = priced["risk"]
        trade = Trade(
            symbol=symbol,
            strategy=strategy,
            bias=priced.get("bias") or "neutral",
            legs=legs,
            quantity=quantity,
            multiplier=float(priced.get("multiplier") or 100.0),
            entry_net=mid,  # replaced by the fill price
            max_loss=float(risk["max_loss"]),
            max_profit=risk.get("max_profit"),
            trend=regime["trend"],
            volatility=regime["volatility"],
            order_id=result["orderId"],
            order_limit=result.get("limitPrice", limit),
            order_at=clock.time(),
        )
        self.book.trades.append(trade)
        self.book.save()
        kind = "debit" if trade.order_limit > 0 else "credit"
        side = "BUY" if trade.order_limit > 0 else "SELL"
        log(
            f"[{symbol}] {side} {trade.describe()} limit {abs(trade.order_limit):.2f} {kind} "
            f"(mid {abs(mid):.2f}, natural {abs(natural):.2f}) | {regime['trend']}, "
            f"{regime['volatility']} vol | max loss ${risk['max_loss'] * quantity:,.0f} "
            f"(#{trade.order_id})"
        )
        return True

    # --- main loop ---

    async def _cycle(self) -> None:
        now = now_ny()
        self.book.roll_day(now.date().isoformat())
        if not is_rth(now):
            return  # equity options trade regular hours only
        held = await self.backend.option_positions()
        await self._sync_orders(held)
        if held is None:
            return  # can't see the broker: don't guess
        await self._reconcile(held)
        if not await self.backend.market_data_live():
            self._note("data", "paused: market data is not live", every=900.0)
            return
        for trade in list(self.book.trades):
            if trade.status == "open":
                await self._manage(trade)
        if self._in_entry_window():
            ours = {leg["conId"] for t in self.book.trades for leg in t.legs}
            await self._scan_entries([p for p in held if p["conId"] not in ours])

    async def flatten_owned(self) -> None:
        """Close only this algo's trades (run_algo's flatten signal): cancel
        working orders, then send every open trade at the natural price and
        wait for the fills. What can't be closed stays in the book for the
        next run."""
        deadline = clock.time() + FLATTEN_WAIT_SECONDS
        for trade in self.book.trades:
            if trade.order_id is not None:
                await self.backend.cancel(trade.order_id)
        while self.book.trades and clock.time() < deadline:
            held = await self.backend.option_positions()
            # Cancelled orders report done here; a timeout forces the rest.
            await self._sync_orders(held)
            for trade in list(self.book.trades):
                if trade.status != "open":
                    continue
                priced, err = await self.backend.option_price_legs(
                    trade.symbol, order_legs(trade.legs), trade.quantity
                )
                if not priced or not await self._close(
                    trade, "flatten", priced["legs"], None, concession=1.0
                ):
                    log(f"[{trade.symbol}] error: could not send the flatten close: {err}")
            if self.book.trades:
                await asyncio.sleep(2.0)
        for trade in self.book.trades:
            log(f"[{trade.symbol}] error: {trade.describe()} still {trade.status} after flatten")

    async def run(self) -> None:
        self._running = True
        resumed = ", ".join(f"{t.symbol} {t.describe()} ({t.status})" for t in self.book.trades)
        log(
            f"algo running via {BACKEND_URL} | symbols={','.join(SYMBOLS)} "
            f"risk/trade=${RISK_PER_TRADE:.0f} total=${MAX_TOTAL_RISK:.0f} max_open={MAX_OPEN} "
            f"new/day={MAX_NEW_PER_DAY} daily_loss=${DAILY_LOSS_LIMIT:.0f} exit_dte={EXIT_DTE}"
        )
        if resumed:
            log(f"resumed from the trade book: {resumed}")
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    run_algo(OptionRegimeAlgo(), log)


if __name__ == "__main__":
    main()
