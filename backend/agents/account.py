"""One brokerage account an agent trades through: the limits there and what the agent holds in it.

Whatever differs between accounts is in here: the backend (one backend is logged in to one TWS), the
order tag, the limits, the positions. A second account is a second ``Account``, nothing more.

The model chooses what to trade and why. This file decides whether an order goes out and how many
shares it is for, and closes a position it can get no stop for. The model reads its refusals, so they
say in plain words what is wrong, and never which kind of account this is.
"""

import asyncio
import contextlib
import functools
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import NoReturn

from agents.config import TradeLimits
from agents.loop import Refused
from app.core.market_calendar import close_shifted, is_rth, is_trading_day, now_ny
from app.core.orders.hedge_math import atr
from utils import BackendClient, order_flags, order_work, session
from utils.fills import exit_realized, read_exit_fill, read_order_realized, realized_today
from utils.run_logger import write_atomic

FIRST_ENTRY, LAST_ENTRY = time(9, 35), time(15, 45)  # New York; the last moves with an early close
STOCK_TYPES = {"COMMON", "ADR", "REIT"}  # news is about companies: no funds
STOPS = {"STP", "STP LMT", "TRAIL", "TRAIL LIMIT"}
EXCHANGES = {"NYSE", "NASDAQ", "AMEX", "ARCA", "BATS"}  # listed, not OTC
CROSS = 0.001  # an entry's limit is this far past the quote, so that it fills
CROSS_OUT = 0.005  # a close's: getting out matters more than the last cents
STOP_ROOM = (
    0.02  # outside the regular session a stop is a stop-limit: its limit is this far past it
)
EDGE = (
    timedelta(minutes=-5),
    timedelta(minutes=10),
)  # no entry this near an extended session's ends
KEEP_EVENTS = 500
SETTLE = timedelta(seconds=60)  # a fresh fill may not show in the positions yet


class NotNow(Refused):
    """No, but maybe later today."""


class WrongAccount(RuntimeError):
    """The backend is logged in to another kind of account than this one was set up for."""


@dataclass(frozen=True)
class Facts:
    """A stock, measured just before the model is asked about it."""

    price: float  # the middle of the quote
    spread: float  # as a share of the price
    day_range: float  # average daily range over 14 sessions in $, overnight gaps included
    today: float  # change since the last close
    week: float  # change over the five sessions before today

    @property
    def moved(self) -> float:
        """How far it went since the last close, up or down, in average daily ranges."""
        return abs(self.price - self.price / (1 + self.today)) / self.day_range


@dataclass(frozen=True)
class Idea:
    """An entry the model asks for."""

    symbol: str
    side: int  # +1 long, -1 short
    conviction: float  # the share of the allowed risk to take
    stop_ranges: float  # the stop's distance in average daily ranges
    hold_days: int
    facts: Facts  # what the model was shown
    event: str
    wrong_if: str
    # Sent again by the caller while it doesn't fill, so a short may rest above the bid, which is all
    # SEC Rule 201 allows in a stock that fell 10%.
    patient: bool = False


@dataclass
class Holding:
    symbol: str
    side: int
    shares: int
    entry: float  # 0 until the fill is known
    stop: float
    stop_id: int | None
    opened: str  # when the order went out: ISO time, New York
    close_by: str  # ISO date
    event: str
    wrong_if: str
    day_range: float = 0.0  # its average daily range in $ at the entry

    @property
    def exit(self) -> str:
        return "SELL" if self.side > 0 else "BUY"


class Book:
    """The agent's positions in one account with their reasons, and what it did today. Saved at every
    change, so a restart finds it again: the ownership ledger knows how many shares, not why they
    were bought or until when. An unreadable file raises: starting without it would forget positions."""

    def __init__(self, path: Path) -> None:
        self.path = path
        saved = json.loads(path.read_text()) if path.exists() else {}
        self.positions = {s: Holding(**h) for s, h in saved.get("positions", {}).items()}
        self.events: list[str] = saved.get("events", [])  # an order was sent for these
        self._day, self._entries = saved.get("day", ""), saved.get("entries", 0)

    def entries(self, day: date) -> int:
        return self._entries if self._day == day.isoformat() else 0

    def sent(self, holding: Holding, day: date) -> None:
        """An entry is about to go out. The position counts from here on: should the answer get lost
        or this process die, its shares are still known."""
        self._day, self._entries = day.isoformat(), self.entries(day) + 1
        if holding.event not in self.events:
            self.events = [*self.events, holding.event][-KEEP_EVENTS:]
        self.positions[holding.symbol] = holding
        self.save()

    def unfilled(self, holding: Holding) -> None:
        """Nothing was bought: it isn't one of the day's entries."""
        if holding.opened[:10] == self._day:
            self._entries -= 1
        self.closed(holding.symbol)

    def closed(self, symbol: str) -> None:
        self.positions.pop(symbol, None)
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        positions = {s: asdict(h) for s, h in self.positions.items()}
        state = {"positions": positions, "events": self.events}
        state |= {"day": self._day, "entries": self._entries}
        write_atomic(str(self.path), json.dumps(state, indent=1))


def is_open(now: datetime, extended: bool) -> bool:
    return is_rth(now) or (extended and session(now) == "EXT")


def may_enter(now: datetime, extended: bool) -> bool:
    """Is it a time for new positions?"""
    if is_rth(now):
        return FIRST_ENTRY <= now.time() < close_shifted(LAST_ENTRY, now)
    return is_open(now, extended) and all(session(now + by) == "EXT" for by in EDGE)


def trading_day_after(day: date, n: int) -> date:
    """The ``n``-th trading day after ``day``."""
    while n > 0:
        day += timedelta(days=1)
        n -= is_trading_day(day)
    return day


def sessions_over(bars: list[dict], now: datetime) -> list[dict]:
    """The daily bars of the regular sessions that are over: after the close today's is one of them."""
    today = now.date().isoformat()
    over = is_trading_day(now.date()) and now.time() >= close_shifted(time(16), now)
    return [b for b in bars if iso_day(b["date"]) < today or (over and iso_day(b["date"]) == today)]


async def facts(backend: BackendClient, symbol: str) -> Facts | None:
    """None without a current two-sided quote or 15 daily bars."""
    quote = await backend.quote(symbol) or {}
    bars = await backend.history(symbol, "1 day", "2 M", use_rth=True)
    past = sessions_over(bars, now_ny())
    day_range = atr(past)
    if not quote.get("bid") or not quote.get("ask") or not quote.get("live") or not day_range:
        return None
    price = (quote["bid"] + quote["ask"]) / 2
    closes = [float(b["close"]) for b in past]
    return Facts(
        price=price,
        spread=(quote["ask"] - quote["bid"]) / price,
        day_range=day_range,
        today=price / closes[-1] - 1,
        week=closes[-1] / closes[-6] - 1,
    )


async def background(backend: BackendClient, symbol: str) -> list[str]:
    """What the platform measures about any stock, in words. What isn't known is left out."""
    said = []
    volume = await backend.rvol(symbol)
    if volume is not None:
        said.append(f"volume so far {volume:.1f} times what is normal by this time of day")
    regime, _ = await backend.option_regime(symbol)
    if regime:
        said.append(f"trend of the last months: {regime['trend'].replace('_', ' ')}")
        rank = regime["indicators"].get("iv_percentile")
        if rank is not None:
            said.append(f"implied volatility higher than on {rank:.0f}% of last year's days")
    return said


def _one_at_a_time(change):
    """Changes to one account wait for each other: two pieces of news on one stock would both find it
    free and buy it twice, a stop moved while the position closes would be left without one."""

    @functools.wraps(change)
    async def alone(self, *args):
        async with self._changing:
            return await change(self, *args)

    return alone


class Account:
    """``mode``: the kind of account ``limits`` were written for (/health ``mode``). It is checked
    before every order: TWS can be logged in to another one since the start."""

    def __init__(
        self,
        name: str,
        backend: BackendClient,
        mode: str,
        limits: TradeLimits,
        book: Book,
        excluded: frozenset[str] = frozenset(),
        log: Callable[[str], None] = print,
    ) -> None:
        assert backend.ledger is not None, "an agent's client needs an owner"
        self.name, self.backend, self.ledger = name, backend, backend.ledger
        self.mode, self.limits, self.book = mode, limits, book
        self.excluded, self.log = excluded, log
        self.ref = backend.headers["X-Order-Ref"]
        self._changing = asyncio.Lock()

    # --- what the model is shown ---

    async def facts(self, symbol: str) -> Facts | None:
        return await facts(self.backend, symbol)

    async def background(self, symbol: str) -> list[str]:
        said = await background(self.backend, symbol)
        if await self.backend.ssr(symbol) is not False:  # as the order's own check
            said.append("it can't be sold short today")
        return said

    # --- orders ---

    @_one_at_a_time
    @order_work
    async def enter(self, idea: Idea) -> dict:
        """Open a position with its stop: attached to the order in the regular session, right after the
        fill outside it, where IB works neither brackets nor plain stops. One order per event, whatever
        becomes of it, unless the idea is a patient one."""
        limit, shares, stop = await self._checked(idea)
        symbol, side, now = idea.symbol, idea.side, now_ny()
        holding = Holding(
            symbol=symbol,
            side=side,
            shares=shares,
            entry=0.0,
            stop=stop,
            stop_id=None,
            opened=now.isoformat(timespec="seconds"),
            close_by=trading_day_after(now.date(), idea.hold_days).isoformat(),
            event=idea.event,
            wrong_if=idea.wrong_if,
            day_range=idea.facts.day_range,
        )
        self.book.sent(holding, now.date())
        action = "BUY" if side > 0 else "SELL"
        if regular := is_rth(now):
            got = await self.backend.enter_with_stop(
                symbol, action, shares, limit, stop, overnight=True
            )
        else:
            flags = order_flags(session(now))
            got = await self.backend.fill_limit(symbol, action, shares, limit, **flags)
        if got is None:  # ``_sync`` finds out from the account
            raise RuntimeError(f"[{symbol}] the entry failed or its outcome is unknown")
        if not got["filled"]:
            self.book.unfilled(holding)
            raise NotNow(f"The order didn't fill at {limit:.2f}: the price moved away. Pass.")
        holding.shares, holding.stop_id = got["filled"], got.get("stopOrderId")
        holding.entry = got["avgFillPrice"] or limit
        self.book.save()
        self.log(
            f"[{symbol}] entered {'LONG' if side > 0 else 'SHORT'} {holding.shares} @ "
            f"{holding.entry:.2f} (stop {stop:.2f}, until {holding.close_by})"
        )
        if holding.stop_id is None and (regular or not await self._restop(holding, stop)):
            await self._bare(holding)
        return {
            "shares": holding.shares * side,
            "average_price": round(holding.entry, 4),
            "stop": stop,
            "close_by": holding.close_by,
        }

    @_one_at_a_time
    @order_work
    async def tighten(self, symbol: str, level: float) -> dict:
        """Move the stop closer to the price, never away from it."""
        holding = await self._current(symbol)
        side, old, level = holding.side, holding.stop, round(level, 2)
        if side * (level - old) <= 0:
            raise Refused(f"The stop is at {old:.2f} and can only move closer to the price.")
        quote = await self.backend.quote(symbol) or {}
        touch = quote.get("bid" if side > 0 else "ask")
        if not touch or not quote.get("live"):
            raise Refused(f"There is no current price for {symbol}.")
        if side * (touch - level) <= 0:
            raise Refused(f"The price is {touch:.2f}: a stop at {level:.2f} would sell at once.")
        await self._unstop(holding)
        for stop in (level, old):
            if await self._restop(holding, stop):
                self.log(f"[{symbol}] stop at {stop:.2f}")
                if stop != level:
                    raise Refused(f"The new stop was rejected. It is back at {stop:.2f}.")
                return {"stop": stop}
        return await self._bare(holding)

    @_one_at_a_time
    @order_work
    async def close(self, symbol: str, why: str = "agent") -> dict:
        """What can't be closed right now (the stock is halted, say) is closed later today: this is its
        last day."""
        if holding := self.book.positions.get(symbol):
            holding.close_by = min(holding.close_by, now_ny().date().isoformat())
            self.book.save()
        return await self._close(await self._current(symbol), why)

    @_one_at_a_time
    @order_work
    async def flatten(self) -> None:
        """Close everything the agent holds, whatever the hour (Stop & flatten)."""
        await self._sync()
        for holding in list(self.book.positions.values()):
            with contextlib.suppress(Refused):  # logged, and its stop is back
                await self._close(holding, "flatten")

    @_one_at_a_time
    @order_work
    async def guard(self) -> None:
        """Every position has one stop, for exactly its shares. A stop whose position is gone is
        cancelled: it stays until cancelled, and would open the reverse position. Call it at the start
        and every minute: a cancel IB never confirmed would otherwise go unnoticed."""
        await self._sync()
        orders = await self.backend.open_orders()
        positions = await self.backend.positions_or_none()
        if orders is None or positions is None:
            return
        stops = [o for o in orders if o.get("orderRef") == self.ref and o["orderType"] in STOPS]
        for order in stops:
            symbol, order_id = order["symbol"], order["orderId"]
            if symbol in self.book.positions:
                continue
            if self.ledger.shares(symbol):
                self.log(f"[{symbol}] error: held, but not in the book. Its stop {order_id} stays")
                continue
            self.log(f"[{symbol}] cancelling stop {order_id}: no position")
            await self.backend.cancel(order_id)
        for symbol, holding in list(self.book.positions.items()):
            mine = [o for o in stops if o["symbol"] == symbol]
            left = [int(o["quantity"] - float(o.get("filled") or 0)) for o in mine]
            if left == [holding.shares]:
                holding.stop_id = mine[0]["orderId"]
                continue
            held = float(holding.side * holding.shares)
            ended = [await self.backend.cancel_confirmed(o["orderId"], symbol, held) for o in mine]
            if any(e != "done" for e in ended):
                continue  # one that filled shows in the account, one that may still work is asked again
            row = positions.get(symbol) or {}
            if holding.side * float(row.get("position") or 0) < holding.shares:
                continue  # just sold, or not shown yet: a stop on them could open the reverse position
            if await self._stop_filled(holding):
                continue
            placed = await self._restop(holding, holding.stop)
            self.log(
                f"[{symbol}] stops working for {left or 'no'} shares, {holding.shares} held: "
                + (f"now one at {holding.stop:.2f}" if placed else "error: none could be placed")
            )
        self.book.save()

    async def _close(self, holding: Holding, why: str) -> dict:
        """Sell the agent's own shares (buy a short back) and only those: the account can hold more of
        the stock, bought by hand. The stop goes first, so that the two can't both sell; whatever is
        left gets it back."""
        symbol, side = holding.symbol, holding.side
        if not holding.entry:
            raise Refused(f"The entry in {symbol} isn't confirmed yet.")
        quote = await self.backend.quote(symbol) or {}
        price = quote.get("bid" if side > 0 else "ask") or await self.backend.price(symbol)
        if not price:
            raise Refused(f"There is no price for {symbol} right now.")
        await self._unstop(holding)
        shares, limit = holding.shares, round(price * (1 - side * CROSS_OUT), 2)
        flags = order_flags(session(now_ny()))
        got = await self.backend.fill_limit(symbol, holding.exit, shares, limit, **flags)
        if got is None:  # maybe sold: ``guard`` asks the account before it puts a stop back
            self.log(f"[{symbol}] close error: the outcome is unknown")
            raise Refused(f"It isn't known yet whether {symbol} was closed.")
        average = None
        if sold := int(got.get("filled") or 0):
            average = await self._sold(holding, sold, why, got["orderId"], got.get("avgFillPrice"))
        if sold < shares:
            back = await self._restop(holding, holding.stop)
            stop = f"{holding.stop:.2f}" if back else "NONE, check the account"
            self.log(f"[{symbol}] close error: {holding.shares} not closed; stop: {stop}")
            raise Refused(f"Only {sold} of the {shares} shares could be closed right now.")
        return {"closed_shares": sold, "average_price": average}

    async def _unstop(self, holding: Holding) -> None:
        """Cancel the stop and wait until it can't trade any more: beside it, whatever comes next
        could sell the shares twice."""
        if holding.stop_id is None:
            return
        symbol, stop_id = holding.symbol, holding.stop_id
        held = float(holding.side * holding.shares)
        ended = await self.backend.cancel_confirmed(stop_id, symbol, held)
        order = await self.backend.order(stop_id) if ended == "filled" else None
        sold = min(int(float((order or {}).get("filled") or 0)), holding.shares)
        if ended != "done" and not sold:
            raise Refused("The stop can't be changed right now. It stays where it is.")
        holding.stop_id = None
        self.book.save()
        if order and sold:
            await self._sold(holding, sold, "stop", stop_id, order.get("avgFillPrice"))
        if holding.shares < 1:
            raise Refused(f"The stop filled just now: {symbol} is closed.")

    async def _restop(self, holding: Holding, level: float) -> bool:
        """A stop for the shares held, once the old one is gone. Before and after the regular session IB
        works stop-limits only; past its limit the price is watched (``BackendClient.stop_failed``)."""
        wide: dict = {}
        if self.limits.extended and not is_rth(now_ny()):
            limit = round(level * (1 - holding.side * STOP_ROOM), 2)
            wide = {"limit_price": limit, "outside_rth": True}
        holding.stop_id = await self.backend.place_stop(
            holding.symbol, holding.shares, level, holding.exit, "GTC", **wide
        )
        if holding.stop_id is not None:
            holding.stop = level
        self.book.save()
        return holding.stop_id is not None

    async def _bare(self, holding: Holding) -> NoReturn:
        """No stop could be placed: a position isn't held without one."""
        symbol = holding.symbol
        self.log(f"[{symbol}] stop error: none could be placed; closing the position")
        try:
            await self._close(holding, "no stop")
        except Refused as e:
            raise RuntimeError(f"[{symbol}] held without a stop: {e}") from e
        raise RuntimeError(f"[{symbol}] no stop could be placed: the position was closed")

    async def _sold(
        self, holding: Holding, shares: int, why: str, order_id: int | None, price: float | None
    ) -> float | None:
        """``shares`` of a position are closed, by ``order_id`` or by hand. Returns their price."""
        symbol, side = holding.symbol, holding.side
        holding.shares -= shares
        if holding.shares > 0:
            self.book.save()
        else:
            self.book.closed(symbol)
        self.ledger.cap(symbol, holding.shares)
        fills, since = self.backend.executions, datetime.fromisoformat(holding.opened)
        of = (symbol, self.ref, "SLD" if side > 0 else "BOT", shares, since)
        price = price or await read_exit_fill(fills, *of)
        realized, how = await read_order_realized(fills, order_id, shares), ""
        if realized is None:
            realized = exit_realized(await fills() or [], *of)
        if realized is None and price:
            realized, how = side * (price - holding.entry) * shares, " est."
        self.log(
            f"[{symbol}] exited {shares} @ {f'{price:.2f}' if price else '?'}"
            + (f" realized={realized:+.2f}{how}" if realized is not None else "")
            + f" ({why})"
            + (f", {holding.shares} left" if holding.shares > 0 else "")
        )
        return price

    @_one_at_a_time
    async def sync(self) -> list[str]:
        """Bring the book in line with the account. Returns the symbols that are gone."""
        return await self._sync()

    async def _sync(self) -> list[str]:
        """A stop that filled, a position closed by hand, an entry whose answer was lost. An
        unreadable account changes nothing."""
        if (
            await self._health() is None
            or (positions := await self.backend.positions_or_none()) is None
        ):
            return []
        gone = []
        for symbol, holding in list(self.book.positions.items()):
            if now_ny() - datetime.fromisoformat(holding.opened) < SETTLE:
                continue
            row = positions.get(symbol) or {}
            held = max(int(holding.side * float(row.get("position") or 0)), 0)
            if not holding.entry:
                self._found_out(holding, held, float(row.get("avgCost") or holding.stop))
                continue
            if held > holding.shares and await self._stop_filled(holding):
                held = 0  # what is left is somebody else's
            if held < holding.shares:
                why = "stop filled or closed by hand"
                await self._sold(holding, holding.shares - held, why, holding.stop_id, None)
                if not held:
                    gone.append(symbol)
        return gone

    async def _stop_filled(self, holding: Holding) -> bool:
        """Where somebody holds more of the stock, or a fill is very fresh, only the stop can tell."""
        order = await self.backend.order(holding.stop_id) if holding.stop_id else None
        return (order or {}).get("status") == "Filled"

    def _found_out(self, holding: Holding, held: int, cost: float) -> None:
        """What became of an entry whose answer was lost."""
        symbol = holding.symbol
        if not held:
            self.book.unfilled(holding)
            self.log(f"[{symbol}] the entry didn't fill")
            return
        holding.shares, holding.entry = min(held, holding.shares), cost
        self.book.save()
        self.ledger.add(symbol, holding.side * holding.shares - self.ledger.shares(symbol))
        self.log(f"[{symbol}] entered after all: {holding.shares} @ {cost:.2f}")

    # --- checks ---

    async def room(self) -> None:
        """``Refused`` while no new position may be opened here, whatever the stock."""
        limits, now = self.limits, now_ny()
        if not may_enter(now, limits.extended):
            last = close_shifted(LAST_ENTRY, now)
            raise Refused(
                f"New positions are opened from {FIRST_ENTRY:%H:%M} to {last:%H:%M} only."
            )
        health = await self._connected()
        if not (health.get("market_data") or {}).get("live"):
            raise Refused("Prices are delayed right now.")
        most = limits.entries_per_day
        if most is not None and self.book.entries(now.date()) >= most:
            raise Refused(f"Today's {most} new positions are used up.")
        if limits.positions is not None and len(self.book.positions) >= limits.positions:
            raise Refused(f"{limits.positions} positions are open, the most allowed.")
        fills = await self.backend.executions()
        if fills is None:
            raise Refused("Today's trades can't be read right now.")
        if realized_today(fills, self.ref, now) <= -limits.day_loss_usd:
            raise Refused("Today's loss limit is reached.")

    async def screen(self, symbol: str) -> Facts:
        """The numbers of a stock that may be traded here. Asked before the model is, since a study
        costs money, and again before the order."""
        limits = self.limits
        if symbol in self.excluded:
            raise Refused(f"{symbol} is traded by another strategy.")
        info = await self.backend.contract_info(symbol, unknown={})
        if info is None:
            raise NotNow(f"{symbol} can't be looked up right now.")
        if info.get("stockType") not in STOCK_TYPES or info.get("primaryExchange") not in EXCHANGES:
            raise Refused(f"{symbol} isn't a listed company stock.")
        facts = await self.facts(symbol)
        if facts is None:
            raise NotNow(f"There is no current price for {symbol}.")
        if facts.price < limits.min_price:
            raise Refused(
                f"{symbol} costs {facts.price:.2f}, under the {limits.min_price:g} minimum."
            )
        if facts.day_range < limits.min_range * facts.price:
            raise Refused(f"{symbol} moves only {facts.day_range / facts.price:.1%} a day.")
        if facts.spread > (limits.max_spread if is_rth(now_ny()) else limits.max_spread_ext):
            raise NotNow(f"The spread is {facts.spread:.2%} of the price, too wide.")
        await self._free(symbol)
        return facts

    async def _checked(self, idea: Idea) -> tuple[float, int, float]:
        """(limit price, shares, stop) of the order, or a refusal. Every limit is checked here."""
        symbol, side, limits = idea.symbol, idea.side, self.limits
        await self._sync()
        await self.room()
        if idea.event in self.book.events and not idea.patient:
            raise Refused("There was an order for this news already.")
        facts, shown = await self.screen(symbol), idea.facts.price
        if abs(facts.price - shown) > limits.max_drift * facts.day_range:
            raise Refused(f"The price went from {shown:.2f} to {facts.price:.2f} meanwhile.")
        touch = facts.price * (1 + side * facts.spread / 2)
        limit = round(touch * (1 + side * CROSS), 2)
        if side < 0 and await self.backend.ssr(symbol) is not False:
            if not idea.patient:
                raise Refused(f"{symbol} can't be sold short today.")
            limit = round(touch + 0.01, 2)
        distance = idea.stop_ranges * facts.day_range
        size = await self.backend.size_today()  # the allocator's: 1 unless the owner sizes it
        risk = limits.risk_usd * idea.conviction * size
        most = limits.position_usd * min(size, 1)  # a cap: a larger size doesn't raise it
        shares = int(min(risk / distance, most / limit))
        stop = round(limit - side * distance, 2)
        if limit > limits.position_usd:
            raise Refused(f"One share costs more than the {limits.position_usd:.0f} allowed.")
        if shares < 1 or stop <= 0:
            raise Refused(f"One share risks {distance:.2f}, more than the {risk:.0f} allowed.")
        return limit, shares, stop

    async def _health(self) -> dict | None:
        """None while the broker isn't connected. TWS can be logged in to another account than at the
        start: what that one holds says nothing about this one, and no order may go there."""
        health = await self.backend.get("/health") or {}
        if not health.get("mode"):
            return None
        if health["mode"] != self.mode:
            raise WrongAccount(
                f"{self.name}: set up for {self.mode}, logged in to {health['mode']}"
            )
        return health

    async def _connected(self) -> dict:
        if (health := await self._health()) is None:
            raise Refused("The broker isn't connected right now.")
        return health

    async def _free(self, symbol: str) -> None:
        """Nobody else may hold the stock or be about to: IB nets an account's shares, so two
        strategies in one stock would trade each other's position."""
        held, orders = await self.backend.positions_or_none(), await self.backend.open_orders()
        if held is None or orders is None:
            raise NotNow("The account can't be read right now.")
        if (held.get(symbol) or {}).get("position"):
            raise NotNow(f"{symbol} is held already.")
        if any(o.get("symbol") == symbol for o in orders):
            raise NotNow(f"There is an order for {symbol} already.")

    async def _current(self, symbol: str) -> Holding:
        """The position as it stands now, ready to be changed."""
        await self._connected()
        await self._sync()
        if symbol not in self.book.positions:
            raise Refused(f"There is no position in {symbol} any more.")
        if not is_open(now_ny(), self.limits.extended):
            raise Refused("The market is closed.")
        return self.book.positions[symbol]


def iso_day(day: object) -> str:
    """A daily bar's date as YYYY-MM-DD (the live backend and the simulator write it differently)."""
    text = str(day)
    return text[:10] if "-" in text else f"{text[:4]}-{text[4:6]}-{text[6:8]}"
