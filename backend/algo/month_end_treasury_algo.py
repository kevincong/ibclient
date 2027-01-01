"""Month-end Treasury algo: hold an intermediate Treasury ETF over the last three
trading days of each month.

Bond index funds and insurers buy duration into the month-end index rebalancing, and
Treasuries have drifted up over the month's last few days (Hartley & Schwarz 2019,
"Predictable End-of-Month Treasury Returns"; Etula, Rinne, Suominen & Vaittinen, RFS 2020).
T is the month's last trading day:
  * entry: METR_NOTIONAL of METR_SYMBOL in the closing auction of T-3 (METR_HOLD_DAYS)
  * exit: all of it in the closing auction of T

Both are market-on-close orders sent at 15:45 (moved by an early close), so each fills at the
official close the evidence is measured on, with no spread. An entry that is refused, or that the
auction doesn't fill, skips the month: a later entry is another trade than the tested one. An exit
always happens: refused or unfilled, it is sold with marketable limits until flat, and a position
found outside its holding days (the algo was down) is sold in the next regular session.

The month's entry order is saved (logs/month_end_treasury.day.json, under its entry day) before it
is sent, so a restart never buys twice and still recognises a fill it didn't see.

No stop by design: the evidence is close to close, the holding period is three days and the
symbol moves a few tenths of a percent a day.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP.

Run (backend must be up):
    python backend/algo/month_end_treasury_algo.py
"""

import asyncio
import os
from datetime import date, datetime, time, timedelta

from utils import (
    BACKEND_URL,
    DEAD_ORDER_STATES,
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
from utils.client import ORDER_DONE_STATES
from utils.day_state import DayState
from utils.market_hours import is_trading_day

OWNER = "month_end_treasury"
SYMBOL = os.environ.get("METR_SYMBOL", "VGIT").strip().upper()
NOTIONAL = float(os.environ.get("METR_NOTIONAL", "9000"))
HOLD_DAYS = int(os.environ.get("METR_HOLD_DAYS", "3"))  # sessions held: entry at the close of T-3
if not 1 <= HOLD_DAYS <= 10:
    raise ValueError(f"METR_HOLD_DAYS must be 1-10, not {HOLD_DAYS}")

CYCLE_SECONDS = 20
MOC_AT = time(15, 45)  # the closing orders go out
MOC_CUTOFF = time(15, 50)  # none after this (NYSE's cutoff; Nasdaq's is 15:55)
CLOSE = time(16, 0)
MOC_SETTLE = timedelta(minutes=2)  # after the close: the auction's fills have been reported
FLATTEN_TRIES = 6  # a flatten asks this often, FLATTEN_PAUSE s apart, for its orders to be gone
FLATTEN_PAUSE = 5.0
ENTRY_GIVE_UP = timedelta(minutes=15)  # after the close: an entry still unfilled is cancelled

QUOTE_BUFFER_PCT = 0.0005  # a sell limit crosses the bid by 0.05%
MAX_SPREAD_PCT = 0.0015  # outside regular hours, a wider market waits for the next session

# Dated lines: it trades on two days a month (scripts/pnl_check.py dates each line by its stamp).
log = make_logger(OWNER, time_fmt="%m-%d %H:%M:%S")


def holding_window(day: date, hold_days: int = HOLD_DAYS) -> tuple[date, date]:
    """(entry day, exit day) of ``day``'s month: its last trading day T and ``hold_days``
    trading days before it."""
    last = (day.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    while not is_trading_day(last):
        last -= timedelta(days=1)
    entry = last
    for _ in range(hold_days):
        entry -= timedelta(days=1)
        while not is_trading_day(entry):
            entry -= timedelta(days=1)
    return entry, last


class MonthEndTreasuryAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner=OWNER)
        self._state = DayState(OWNER)
        self._exit_moc: tuple[date, int | None] | None = None  # (day, order id) of the exit MOC
        self._said: set[tuple] = set()  # once-a-day log lines already written
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    def _say_once(self, day: date, msg: str) -> None:
        if (day, msg) not in self._said:
            self._said.add((day, msg))
            log(msg)

    # --- what is held and what works ---

    async def _held(self) -> int | None:
        """This algo's own shares; None when the positions read failed."""
        positions = await self.backend.positions_or_none()
        if positions is None:
            return None
        own = self.backend.ledger.owned(positions).get(SYMBOL) or {}
        return max(0, int(own.get("position") or 0))

    async def _own_orders(self, action: str) -> list[dict] | None:
        """This algo's working orders on SYMBOL; None when the list couldn't be read."""
        orders = await self.backend.open_orders()
        if orders is None:
            return None
        return [
            o
            for o in orders
            if o.get("symbol") == SYMBOL
            and o.get("action") == action
            and o.get("orderRef") == f"algo:{OWNER}"
        ]

    # --- entry ---

    async def _enter(self, entry_day: date) -> None:
        """One market-on-close buy, once a month: whatever its outcome, the month isn't tried again."""
        if not await self.backend.market_data_live():
            return  # sized off the live quote; retried until the cutoff
        quote = await self.backend.quote(SYMBOL)
        positions = await self.backend.positions_or_none()
        if not quote or not quote.get("ask") or positions is None:
            return
        shares = int(NOTIONAL * await self.backend.size_today() // quote["ask"])
        if shares < 1:
            self._say_once(entry_day, f"[{SYMBOL}] ${NOTIONAL:.0f} buys < 1 share")
            return
        before = float((positions.get(SYMBOL) or {}).get("position") or 0)
        sent = {"shares": shares, "before": before, "order_id": None, "done": False}
        if not self._state.save(entry_day, **sent):
            # Without the record a restart could buy again: no record, no order.
            self._say_once(entry_day, f"[{SYMBOL}] entry skipped: its record couldn't be saved")
            return
        result = await self.backend.place_on_close(SYMBOL, "BUY", shares)
        status = (result or {}).get("status")
        if result and result.get("orderId"):
            self._state.save(entry_day, **sent | {"order_id": result["orderId"]})
        if result and status not in DEAD_ORDER_STATES:
            log(f"[{SYMBOL}] MOC BUY {shares} sent @ ~{quote['ask']:.2f} ({status})")
        else:
            # No answer isn't a refusal for certain: the record stays open and _settle_entry
            # looks at the account after the close.
            log(f"[{SYMBOL}] MOC BUY {shares} not accepted ({status})")

    async def _settle_entry(
        self, entry_day: date, state: dict, now: datetime, ended: bool = False
    ) -> None:
        """After the entry's close: book what the auction filled, from the order, or from the
        account's position when the backend no longer knows the order (it restarted). ``ended``
        (a flatten, once no entry order works any more): book it now."""
        close_at = datetime.combine(
            entry_day, close_shifted(CLOSE, _at(entry_day, now)), now.tzinfo
        )
        if now < close_at + MOC_SETTLE and not ended:
            return
        shares, order_id = int(state["shares"]), state.get("order_id")
        order = await self.backend.order(order_id) if order_id else None
        if order is not None:
            filled = int(order.get("filled") or 0)
            if filled < shares and order.get("status") not in DEAD_ORDER_STATES:
                if now < close_at + ENTRY_GIVE_UP:
                    return  # the report may still be on its way
                await self.backend.cancel_confirmed(order_id)
                order = await self.backend.order(order_id) or order
                filled = int(order.get("filled") or 0)
        else:
            if order_id and now < close_at + ENTRY_GIVE_UP:
                return  # a failed read, not yet a forgotten order
            positions = await self.backend.positions_or_none()
            if positions is None:
                return
            now_held = float((positions.get(SYMBOL) or {}).get("position") or 0)
            filled = int(min(shares, max(0.0, now_held - float(state.get("before") or 0))))
        if not self._state.save(entry_day, **state | {"done": True, "filled": filled}):
            return
        owned = self.backend.ledger.shares(SYMBOL)
        if filled > owned:
            self.backend.ledger.add(SYMBOL, filled - owned)
        if filled:
            price = (order or {}).get("avgFillPrice")
            at = f" @ {price:.2f}" if price else ""
            log(f"[{SYMBOL}] BOUGHT {filled}{at} in the closing auction")
        else:
            log(f"[{SYMBOL}] entry not filled in the auction: month skipped")

    # --- exit ---

    async def _exit(self, held: int, exit_day: date, now: datetime) -> None:
        """Sell what is held: in the closing auction of the exit day, else with limits."""
        today, clock = now.date(), now.time()
        working = await self._own_orders("SELL")
        if working is None:
            return  # an unknown order may be selling it: never a second one beside it
        settled = close_shifted((datetime.combine(today, CLOSE) + MOC_SETTLE).time(), now)
        if working:
            if clock < settled:
                return  # the closing auction has it
            for o in working:
                if await self.backend.cancel_confirmed(o.get("orderId"), SYMBOL, held) != "done":
                    return  # filled or unknown: read the position again next cycle
        elif self._exit_moc and self._exit_moc[0] == today and clock < settled:
            order_id = self._exit_moc[1]
            order = await self.backend.order(order_id) if order_id else None
            if order_id and (order is None or order.get("status") not in DEAD_ORDER_STATES):
                return  # just filled (or unread): the position follows
        if today == exit_day and clock < close_shifted(MOC_AT, now):
            return  # before the open too: today's exit is the closing auction
        if today == exit_day and is_rth(now):
            tried = self._exit_moc is not None and self._exit_moc[0] == today
            if clock < close_shifted(MOC_CUTOFF, now) and not tried:
                await self.backend.quote(SYMBOL)
                result = await self.backend.place_on_close(SYMBOL, "SELL", held)
                status = (result or {}).get("status")
                if result and result.get("orderId") and status not in DEAD_ORDER_STATES:
                    self._exit_moc = (today, result["orderId"])
                    log(f"[{SYMBOL}] MOC SELL {held} sent ({status})")
                else:
                    self._exit_moc = (today, None)
                    log(f"[{SYMBOL}] MOC SELL {held} not accepted ({status}); selling with a limit")
                return  # the next cycle reads the open orders before anything else is sent
        await self._sell_limit(held, now, "month end" if today == exit_day else "past its exit day")

    async def _sell_limit(self, shares: int, now: datetime, why: str) -> None:
        name = session(now)
        if name not in ("RTH", "EXT") or not await self.backend.market_data_live():
            return
        quote = await self.backend.quote(SYMBOL)
        bid, spread = (quote or {}).get("bid"), (quote or {}).get("spread_pct")
        if not bid:
            return
        if name == "EXT" and (spread is None or spread > MAX_SPREAD_PCT):
            self._say_once(now.date(), f"[{SYMBOL}] exit waits: spread too wide outside RTH")
            return
        limit = round(bid * (1 - QUOTE_BUFFER_PCT), 2)
        result = await self.backend.fill_limit(SYMBOL, "SELL", shares, limit, **order_flags(name))
        filled = int((result or {}).get("filled") or 0)
        if filled:
            net = await fills.read_order_realized(
                self.backend.executions, (result or {}).get("orderId"), filled
            )
            log(f"[{SYMBOL}] closed: SOLD {filled}/{shares} @ ~{limit:.2f} ({why}){_realized(net)}")
        else:
            log(f"[{SYMBOL}] exit unfilled ({why}); retrying next cycle")

    async def _book_exit_moc(self) -> None:
        """The exit MOC's fill: log its realized P&L and drop the shares from the ledger."""
        if not self._exit_moc or not self._exit_moc[1]:
            return
        order = await self.backend.order(self._exit_moc[1])
        filled = int((order or {}).get("filled") or 0)
        if not order or order.get("status") not in ORDER_DONE_STATES or not filled:
            return
        order_id, self._exit_moc = self._exit_moc[1], (self._exit_moc[0], None)
        self.backend.cap_owned(SYMBOL, max(0, self.backend.ledger.shares(SYMBOL) - filled))
        net = await fills.read_order_realized(self.backend.executions, order_id, filled)
        price = order.get("avgFillPrice")
        at = f" @ {price:.2f}" if price else ""
        log(
            f"[{SYMBOL}] closed: SOLD {filled}{at} in the closing auction (month end){_realized(net)}"
        )

    # --- main loop ---

    async def _cycle(self) -> None:
        now = now_ny()
        entry_day, exit_day = holding_window(now.date())
        # An entry of last month still open (the algo was down since) is settled first.
        for day in (holding_window(entry_day.replace(day=1) - timedelta(days=1))[0], entry_day):
            state = self._state.load(day)
            if state and not state.get("done"):
                await self._settle_entry(day, state, now)
                return
        await self._book_exit_moc()
        held = await self._held()
        if held is None:
            return
        if held:
            if entry_day <= now.date() < exit_day:
                return  # its holding days
            await self._exit(held, exit_day, now)
        elif (
            now.date() == entry_day
            and is_rth(now)
            and close_shifted(MOC_AT, now) <= now.time() < close_shifted(MOC_CUTOFF, now)
            and not self._state.load(entry_day)
        ):
            await self._enter(entry_day)

    async def flatten_owned(self) -> None:
        """Sell only this algo's shares, once none of its own orders works any more: a sell beside
        a closing order that still fills would sell twice, into a short, and an entry left working
        would buy at the close with nobody watching. Not certain after FLATTEN_TRIES: nothing is
        sold and the log says so."""
        for attempt in range(FLATTEN_TRIES):
            if attempt:
                await asyncio.sleep(FLATTEN_PAUSE)
            if problem := await self._cancel_own():
                continue
            now = now_ny()
            entry_day, _ = holding_window(now.date())
            state = self._state.load(entry_day)
            if state and not state.get("done"):
                await self._settle_entry(entry_day, state, now, ended=True)
                if not (self._state.load(entry_day) or {}).get("done"):
                    problem = "what the entry order bought is unknown"
                    continue
            break
        else:
            log(f"[{SYMBOL}] flatten error: {problem}; nothing sold, check the account")
            return
        held = await self._held()
        if held:
            await self._sell_limit(held, now, "flatten")

    async def _cancel_own(self) -> str | None:
        """Cancel this algo's working orders; why a sell now could trade beside one, else None."""
        held = await self._held()
        for action in ("BUY", "SELL"):
            orders = await self._own_orders(action)
            if orders is None or held is None:
                return "open orders or positions unreadable, an order may still be working"
            for o in orders:
                order_id = o.get("orderId")
                ended = await self.backend.cancel_confirmed(order_id, SYMBOL, held)
                if ended == "unknown":
                    return f"the cancel of {action} order {order_id} isn't confirmed"
                if ended == "filled":  # the positions follow: read everything again
                    return f"{action} order {order_id} filled while it was being cancelled"
        return None

    async def _reconcile(self) -> None:
        """A restart keeps its own shares (ledger) and the exit MOC it already sent."""
        for o in await self.backend.open_orders_answered():
            if (
                o.get("symbol") == SYMBOL
                and o.get("action") == "SELL"
                and o.get("orderRef") == f"algo:{OWNER}"
            ):
                self._exit_moc = (now_ny().date(), o.get("orderId"))
                log(f"[{SYMBOL}] exit order {o.get('orderId')} already working")
        held = await self._held()
        if held:
            log(f"adopted existing holding: {SYMBOL} x{held}")

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        entry_day, exit_day = holding_window(now_ny().date())
        log(
            f"algo running via {BACKEND_URL} | {SYMBOL} ${NOTIONAL:.0f}, last {HOLD_DAYS} trading "
            f"days of the month | this month: buy at the close of {entry_day}, sell at the close "
            f"of {exit_day}"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def _at(day: date, now: datetime) -> datetime:
    """Noon of ``day``: ``close_shifted`` takes the day's own close from it."""
    return datetime.combine(day, time(12), now.tzinfo)


def _realized(net: float | None) -> str:
    return "" if net is None else f" realized={net:+.2f} net"


def main() -> None:
    run_algo(MonthEndTreasuryAlgo(), log)


if __name__ == "__main__":
    main()
