"""One brokerage account an agent trades through: the limits there and what the agent holds in it.

Whatever differs between accounts is in here: the backend (one backend is logged in to one TWS), the
order tag, the limits, the positions. A second account is a second ``Account``, nothing more.

The model chooses what to trade and why. This file decides whether an order goes out and how many
shares it is for, and closes a position it can get no stop for. The model reads its refusals, so they
say in plain words what is wrong, and never which kind of account this is.
"""

import asyncio
import functools
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import NoReturn

from agents.config import TradeLimits
from agents.loop import Refused
from app.core.hedge_math import atr
from app.core.market_calendar import close_shifted, is_rth, is_trading_day, now_ny
from utils import BackendClient, order_work
from utils.fills import read_exit_fill, realized_today
from utils.run_logger import write_atomic

FIRST_ENTRY, LAST_ENTRY = time(9, 35), time(15, 45)  # New York; the last moves with an early close
STOCK_TYPES = {"COMMON", "ADR", "REIT"}  # news is about companies: no funds
STOPS = {"STP", "STP LMT", "TRAIL", "TRAIL LIMIT"}
EXCHANGES = {"NYSE", "NASDAQ", "AMEX", "ARCA", "BATS"}  # listed, not OTC
CROSS = 0.001  # an entry's limit is this far past the quote, so that it fills
KEEP_EVENTS = 500
SETTLE = timedelta(seconds=60)  # a fresh fill may not show in the positions yet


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


@dataclass
class Holding:
    symbol: str
    side: int
    shares: int
    entry: float
    stop: float
    stop_id: int | None
    opened: str  # ISO time, New York
    close_by: str  # ISO date
    event: str
    wrong_if: str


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

    def tried(self, event: str) -> None:
        self.events = [*self.events, event][-KEEP_EVENTS:]
        self.save()

    def opened(self, holding: Holding, day: date) -> None:
        self._day, self._entries = day.isoformat(), self.entries(day) + 1
        self.positions[holding.symbol] = holding
        self.save()

    def closed(self, symbol: str) -> None:
        self.positions.pop(symbol, None)
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        positions = {s: asdict(h) for s, h in self.positions.items()}
        state = {"positions": positions, "events": self.events}
        state |= {"day": self._day, "entries": self._entries}
        write_atomic(str(self.path), json.dumps(state, indent=1))


def trading_day_after(day: date, n: int) -> date:
    """The ``n``-th trading day after ``day``."""
    while n > 0:
        day += timedelta(days=1)
        n -= is_trading_day(day)
    return day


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
        """None without a two-sided quote or 15 daily bars."""
        quote = await self.backend.quote(symbol) or {}
        bars = await self.backend.history(symbol, "1 day", "2 M", use_rth=True)
        today = now_ny().date().isoformat()
        past = [b for b in bars if _iso(b["date"]) < today]
        day_range = atr(past)
        if not quote.get("bid") or not quote.get("ask") or not day_range:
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

    # --- orders ---

    @_one_at_a_time
    @order_work
    async def enter(self, idea: Idea) -> dict:
        """Open a position with its stop attached. One order per event, whatever becomes of it."""
        limit, shares, stop = await self._checked(idea)
        symbol, side = idea.symbol, idea.side
        self.book.tried(idea.event)
        action = "BUY" if side > 0 else "SELL"
        got = await self.backend.enter_with_stop(
            symbol, action, shares, limit, stop, overnight=True
        )
        if got is None:
            raise RuntimeError(f"[{symbol}] the entry failed or its outcome is unknown")
        if not got["filled"]:
            raise Refused(f"The order didn't fill at {limit:.2f}: the price moved away. Pass.")
        now = now_ny()
        holding = Holding(
            symbol=symbol,
            side=side,
            shares=got["filled"],
            entry=got["avgFillPrice"] or limit,
            stop=stop,
            stop_id=got["stopOrderId"],
            opened=now.isoformat(timespec="seconds"),
            close_by=trading_day_after(now.date(), idea.hold_days).isoformat(),
            event=idea.event,
            wrong_if=idea.wrong_if,
        )
        self.book.opened(holding, now.date())
        self.log(
            f"[{symbol}] entered {'LONG' if side > 0 else 'SHORT'} {holding.shares} @ "
            f"{holding.entry:.2f} (stop {stop:.2f}, until {holding.close_by})"
        )
        if holding.stop_id is None:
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
        side, level = holding.side, round(level, 2)
        if side * (level - holding.stop) <= 0:
            raise Refused(
                f"The stop is at {holding.stop:.2f} and can only move closer to the price."
            )
        quote = await self.backend.quote(symbol) or {}
        touch = quote.get("bid" if side > 0 else "ask")
        if not touch or side * (touch - level) <= 0:
            raise Refused(
                f"The price is {touch or 'unknown'}: a stop at {level:.2f} would sell at once."
            )
        # Never two stops on one position: the old one has to be gone before the new one goes out.
        ended = await self.backend.cancel_confirmed(
            holding.stop_id, symbol, float(side * holding.shares)
        )
        if ended == "filled":
            raise Refused(f"The stop filled just now: {symbol} is closed.")
        if ended != "done":
            raise Refused("The stop couldn't be moved right now. It stays where it is.")
        action = "SELL" if side > 0 else "BUY"
        for stop in (level, holding.stop):
            stop_id = await self.backend.place_stop(symbol, holding.shares, stop, action, "GTC")
            if stop_id is not None:
                holding.stop, holding.stop_id = stop, stop_id
                self.book.save()
                self.log(f"[{symbol}] stop at {stop:.2f}")
                if stop != level:
                    raise Refused(f"The new stop was rejected. It is back at {stop:.2f}.")
                return {"stop": stop}
        holding.stop_id = None
        return await self._bare(holding)

    @_one_at_a_time
    @order_work
    async def close(self, symbol: str) -> dict:
        return await self._close(await self._current(symbol))

    @_one_at_a_time
    async def guard(self) -> None:
        """Every position has its stop working, or gets it back; a stop whose position is gone is
        cancelled (it stays until cancelled, and would open the reverse position). Call it at the start
        and every few minutes: a cancel IB never confirmed would otherwise go unnoticed."""
        await self.sync()
        orders = await self.backend.open_orders()
        if orders is None:
            return
        mine = [o for o in orders if o.get("orderRef") == self.ref and o["orderType"] in STOPS]
        for order in mine:
            if order["symbol"] not in self.book.positions:
                self.log(f"[{order['symbol']}] cancelling stop {order['orderId']}: no position")
                await self.backend.cancel(order["orderId"])
        for symbol, holding in list(self.book.positions.items()):
            stops = [o for o in mine if o["symbol"] == symbol]
            if stops:  # one still being cancelled counts: looked at again next time
                holding.stop_id = stops[0]["orderId"]
                continue
            action = "SELL" if holding.side > 0 else "BUY"
            holding.stop_id = await self.backend.place_stop(
                symbol, holding.shares, holding.stop, action, "GTC"
            )
            placed = f"put back at {holding.stop:.2f}" if holding.stop_id else "error: none placed"
            self.log(f"[{symbol}] no stop was working: {placed}")
        self.book.save()

    async def _bare(self, holding: Holding) -> NoReturn:
        """No stop could be placed: a position isn't held without one."""
        self.log(f"[{holding.symbol}] stop error: none could be placed; closing the position")
        await self._close(holding)
        raise RuntimeError(f"[{holding.symbol}] no stop could be placed: the position was closed")

    async def _close(self, holding: Holding) -> dict:
        symbol, side = holding.symbol, "SLD" if holding.side > 0 else "BOT"
        if not await self.backend.close_symbol(symbol):
            if self.backend.close_found_flat(symbol):
                self.book.closed(symbol)
                raise Refused(f"{symbol} was closed already: its stop filled.")
            # The close cancels the stop first: put back what is missing of it.
            action = "SELL" if holding.side > 0 else "BUY"
            covered = await self.backend.protect(
                symbol, holding.shares, holding.stop, action, tif="GTC"
            )
            self.log(
                f"[{symbol}] close error: not closed; stop: {covered or 'NONE, check the account'}"
            )
            raise Refused(f"{symbol} couldn't be closed right now.")
        opened = datetime.fromisoformat(holding.opened)
        price = await read_exit_fill(
            self.backend.executions, symbol, self.ref, side, holding.shares, opened
        )
        self.ledger.cap(symbol, 0)
        self.book.closed(symbol)
        self.log(f"[{symbol}] exited {holding.shares} @ {f'{price:.2f}' if price else 'unknown'}")
        return {"closed_shares": holding.shares, "average_price": price}

    async def sync(self) -> list[str]:
        """Bring the book in line with the account: a stop that filled, a position closed by hand.
        Returns the symbols that are gone. An unreadable account changes nothing. Nobody else trades
        these stocks (``_free``), so what the account holds of them is the agent's."""
        positions = await self.backend.positions_or_none()
        if positions is None:
            return []
        gone = []
        for symbol, holding in list(self.book.positions.items()):
            held = int(holding.side * float((positions.get(symbol) or {}).get("position") or 0))
            age = now_ny() - datetime.fromisoformat(holding.opened)
            if held >= holding.shares or age < SETTLE:
                continue
            if held < 1:
                self.book.closed(symbol)
                gone.append(symbol)
            else:
                holding.shares = held
                self.book.save()
        return gone

    # --- checks ---

    async def _checked(self, idea: Idea) -> tuple[float, int, float]:
        """(limit price, shares, stop) of the order, or a refusal. Every limit is checked here."""
        symbol, side, facts, limits = idea.symbol, idea.side, idea.facts, self.limits
        now = now_ny()
        if not is_rth(now) or not FIRST_ENTRY <= now.time() < close_shifted(LAST_ENTRY, now):
            last = close_shifted(LAST_ENTRY, now)
            raise Refused(
                f"New positions are opened from {FIRST_ENTRY:%H:%M} to {last:%H:%M} only."
            )
        await self._connected()
        if symbol in self.excluded:
            raise Refused(f"{symbol} is traded by another strategy.")
        if idea.event in self.book.events:
            raise Refused("There was an order for this news already.")
        if self.book.entries(now.date()) >= limits.entries_per_day:
            raise Refused(f"Today's {limits.entries_per_day} new positions are used up.")
        await self._free(symbol)
        await self.sync()
        if len(self.book.positions) >= limits.positions:
            raise Refused(f"{limits.positions} positions are open, the most allowed.")
        fills = await self.backend.executions()
        if fills is None:
            raise Refused("Today's trades can't be read right now.")
        if realized_today(fills, self.ref, now) <= -limits.day_loss_usd:
            raise Refused("Today's loss limit is reached.")
        info = await self.backend.contract_info(symbol) or {}
        if info.get("stockType") not in STOCK_TYPES or info.get("primaryExchange") not in EXCHANGES:
            raise Refused(f"{symbol} isn't a listed company stock.")
        quote = await self.backend.quote(symbol) or {}
        bid, ask = quote.get("bid"), quote.get("ask")
        if not bid or not ask or not quote.get("live"):
            raise Refused(f"There is no current price for {symbol}.")
        price = (bid + ask) / 2
        if price < limits.min_price:
            raise Refused(f"{symbol} costs {price:.2f}, under the {limits.min_price:g} minimum.")
        if (ask - bid) / price > limits.max_spread:
            raise Refused(f"The spread is {(ask - bid) / price:.2%} of the price, too wide.")
        if abs(price - facts.price) > limits.max_drift * facts.day_range:
            raise Refused(f"The price went from {facts.price:.2f} to {price:.2f} meanwhile.")
        if side < 0 and await self.backend.ssr(symbol) is not False:
            raise Refused(f"{symbol} can't be sold short today.")
        limit = round((ask if side > 0 else bid) * (1 + side * CROSS), 2)
        distance = idea.stop_ranges * facts.day_range
        risk = limits.risk_usd * idea.conviction
        shares = int(min(risk / distance, limits.position_usd / limit))
        stop = round(limit - side * distance, 2)
        if limit > limits.position_usd:
            raise Refused(f"One share costs more than the {limits.position_usd:.0f} allowed.")
        if shares < 1 or stop <= 0:
            raise Refused(f"One share risks {distance:.2f}, more than the {risk:.0f} allowed.")
        return limit, shares, stop

    async def _connected(self) -> None:
        health = await self.backend.get("/health") or {}
        if not health.get("mode"):
            raise Refused("The broker isn't connected right now.")
        if health["mode"] != self.mode:
            raise WrongAccount(
                f"{self.name}: set up for {self.mode}, logged in to {health['mode']}"
            )
        if not (health.get("market_data") or {}).get("live"):
            raise Refused("Prices are delayed right now.")

    async def _free(self, symbol: str) -> None:
        """Nobody else may hold the stock or be about to: IB nets an account's shares, so two
        strategies in one stock would trade each other's position."""
        held, orders = await self.backend.positions_or_none(), await self.backend.open_orders()
        if held is None or orders is None:
            raise Refused("The account can't be read right now.")
        if (held.get(symbol) or {}).get("position"):
            raise Refused(f"{symbol} is held already.")
        if any(o.get("symbol") == symbol for o in orders):
            raise Refused(f"There is an order for {symbol} already.")

    async def _current(self, symbol: str) -> Holding:
        """The position as it stands now, ready to be changed."""
        await self._connected()
        await self.sync()
        if symbol not in self.book.positions:
            raise Refused(f"There is no position in {symbol} any more.")
        if not is_rth(now_ny()):
            raise Refused("The market is closed.")
        return self.book.positions[symbol]


def _iso(day: object) -> str:
    """A daily bar's date as YYYY-MM-DD (the live backend and the simulator write it differently)."""
    text = str(day)
    return text[:10] if "-" in text else f"{text[:4]}-{text[4:6]}-{text[6:8]}"
