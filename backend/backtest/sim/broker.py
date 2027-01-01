"""The simulated broker: orders, fills, positions, commissions.

Orders are evaluated once per simulated second against ``synth.MarketSim``:

* A limit takes liquidity from the book when it arrives (level by level, up
  to its price); what is left rests and fills at its limit once the touch
  crosses it (``passive_fill="touch"``: already when the last price gets
  there).
* Stops and trailing stops trigger on the last price and then fill as market
  orders against the book. IB's adjustable stop (bracket ``stop_adjust_*``)
  moves the stop, or turns it into a $-trail, when the trigger is touched.
* Bracket children go live when the parent fills; OCA groups cancel (type 1)
  or reduce (types 2/3) the other orders on a fill.
* Orders without ``outside_rth`` only work in the regular session; DAY orders
  are cancelled when the date changes.
* Commissions follow IBKR Pro fixed pricing, per order.
* With ``sim.ssr=1``, SEC Rule 201: a sell that opens or adds to a short while the
  symbol is restricted (``MarketSim.ssr``) can't execute at or below the bid. When it
  arrives its limit (a market order: none) is raised to a tick above the bid, as the
  exchanges re-price such orders, and it rests there like any limit. The re-priced
  level stays put when the bid moves (no further sliding).

Not modelled: queue position, market impact beyond the visible levels, short
availability, margin, rejections.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, time

from app.core.market_calendar import NY, close_shifted, is_trading_day, rth_close
from app.core.orders import costs
from app.core.orders.price_ticks import round_to_tick
from backtest.bars import ny_date
from backtest.sim.synth import MarketSim, SimParams

WORKING = ("PreSubmitted", "Submitted")
ON_CLOSE = ("MOC", "LOC")  # closing-auction orders
ON_CLOSE_CUTOFF = time(15, 50)  # the earliest exchange cutoff (NYSE; Nasdaq 15:55), close-shifted


@dataclass
class Order:
    id: int
    symbol: str
    action: str  # BUY / SELL
    quantity: int
    type: str  # LMT / STP / TRAIL / MKT / MOC / LOC
    created: float
    limit: float | None = None
    stop: float | None = None
    trail_pct: float | None = None
    trail_amount: float | None = None
    tif: str = "DAY"
    outside_rth: bool = False
    exchange: str = "SMART"
    parent_id: int | None = None
    oca_group: str | None = None
    oca_type: int | None = None
    ref: str | None = None
    adjust: dict | None = None  # {"trigger", "stop", "trail"}: IB adjustable stop
    status: str = "Submitted"
    active: bool = True  # False: a bracket child waiting for its parent
    filled: int = 0
    avg: float = 0.0
    commission: float = 0.0
    value: float = 0.0  # traded notional so far
    rested: bool = False  # a limit that has had its chance to take liquidity
    triggered: bool = False  # a stop that has become a market order
    best: float | None = None  # a trail's reference price
    ssr: bool = False  # re-priced above the bid under Rule 201 (sim.ssr)

    @property
    def working(self) -> bool:
        return self.status in WORKING

    @property
    def remaining(self) -> int:
        return self.quantity - self.filled


@dataclass
class Position:
    qty: int = 0  # signed
    avg: float = 0.0  # average cost per share, opening commissions included (as IB reports)
    realized: float = 0.0
    changed: float = 0.0  # time of the last fill


@dataclass
class Trip:
    """One round trip: flat -> position -> flat."""

    symbol: str
    side: int
    entry_time: float
    ref: str | None
    shares: int = 0  # the most held
    cost: float = 0.0  # sum of opening price x shares
    opened: int = 0
    proceeds: float = 0.0
    closed: int = 0
    pnl: float = 0.0  # net of all commissions
    fees: float = 0.0
    exit_time: float = 0.0
    exit_type: str = ""
    fills: int = 0


class SimBroker:
    def __init__(self, market: MarketSim, params: SimParams) -> None:
        self.market, self.params = market, params
        self.orders: dict[int, Order] = {}
        self.live: dict[int, Order] = {}  # working orders
        self.positions: dict[str, Position] = {}
        self.executions: list[dict] = []
        self.trips: list[Trip] = []  # closed round trips
        self._open_trips: dict[str, Trip] = {}
        self._next_id = 0
        self._last = 0  # last second evaluated
        self._day = None

    # --- time ---

    def advance(self, now: float) -> None:
        """Evaluate working orders for every second up to ``now``."""
        end = int(now)
        if end <= self._last:
            return
        day = ny_date(now)
        if day != self._day:
            if self._day is not None:
                for order in list(self.live.values()):
                    if order.tif == "DAY" and ny_date(order.created) < day:
                        self._cancel(order)
            self._day = day
        if self.live and self._last:
            for sec in range(self._last + 1, end + 1):
                for order in list(self.live.values()):
                    if order.active and order.working:
                        self._evaluate(order, sec)
                if not self.live:
                    break
        self._last = end

    # --- orders ---

    def place(self, now: float, **fields) -> Order:
        self.advance(now)
        self._next_id += 1
        order = Order(id=self._next_id, created=now, **fields)
        if order.type in ON_CLOSE and not self._before_cutoff(now):
            order.status = "Inactive"  # too late for today's auction: the exchange refuses it
            self.orders[order.id] = order
            return order
        if order.type in ON_CLOSE and order.oca_group and (order.oca_type or 1) in (1, 2):
            # IB: "Rejected by System: Invalid OCA handling method" (an on-close order in a
            # blocking OCA group; 12-14, every MOC gap sent while the simulator filled them)
            order.status = "Inactive"
            self.orders[order.id] = order
            return order
        if order.type in ("STP", "TRAIL", *ON_CLOSE) or not order.active:
            order.status = "PreSubmitted"
        self.orders[order.id] = self.live[order.id] = order
        if order.active:
            self._evaluate(order, int(now))
        return order

    def cancel(self, order_id: int, now: float) -> bool:
        self.advance(now)
        order = self.orders.get(order_id)
        if order is None or not order.working:
            return False
        self._cancel(order)
        return True

    def cancel_all(self, now: float) -> int:
        self.advance(now)
        count = len(self.live)
        for order in list(self.live.values()):
            self._cancel(order)
        return count

    def _cancel(self, order: Order) -> None:
        if not order.working:
            return
        order.status = "Cancelled"
        self.live.pop(order.id, None)
        if not order.filled:  # an unfilled parent takes its attached children with it
            for child in list(self.live.values()):
                if child.parent_id == order.id:
                    self._cancel(child)

    @staticmethod
    def _before_cutoff(now: float) -> bool:
        """Whether an on-close order sent at ``now`` makes today's closing auction: a trading day,
        before the cutoff (15:50, moved earlier on an early close)."""
        t = datetime.fromtimestamp(now, NY)
        return is_trading_day(t.date()) and t.time() <= close_shifted(ON_CLOSE_CUTOFF, t)

    @staticmethod
    def _auction_second(sec: int) -> bool:
        """The regular session's last second, where the closing auction is filled."""
        d = ny_date(sec)
        return sec == int(datetime.combine(d, rth_close(d), NY).timestamp()) - 1

    def _evaluate(self, order: Order, sec: int) -> None:
        s = self.market.series(order.symbol, sec)
        if s is None:
            return
        i = s.index(sec)
        if order.type in ON_CLOSE:
            # The closing auction: the whole order at the official close (the day's daily bar; the
            # session's last price without one), no spread, no book; a limit-on-close the auction
            # price doesn't reach goes unfilled (cancelled)
            if not self._auction_second(sec):
                return
            price = self.market.auction_price(order.symbol, sec) or s.px[i]
            buy = order.action == "BUY"
            if order.type == "LOC" and (price > order.limit if buy else price < order.limit):
                self._cancel(order)
                return
            self._fill(order, order.remaining, price, sec)
            return
        if not (s.is_rth(sec) or order.outside_rth or order.exchange == "OVERNIGHT"):
            return
        bid, ask, last = s.bid[i], s.ask[i], s.px[i]
        buy = order.action == "BUY"

        if order.type in ("STP", "TRAIL") and not order.triggered:
            adjust = order.adjust
            if adjust and (last <= adjust["trigger"] if buy else last >= adjust["trigger"]):
                order.stop, order.adjust = adjust["stop"], None
                if adjust.get("trail"):
                    order.type, order.trail_amount, order.best = "TRAIL", adjust["trail"], last
            if order.type == "TRAIL":
                order.best = (
                    last
                    if order.best is None
                    else min(order.best, last)
                    if buy
                    else max(order.best, last)
                )
                distance = order.trail_amount or order.best * (order.trail_pct or 0) / 100
                level = round_to_tick(order.best + distance if buy else order.best - distance)
                order.stop = (
                    level
                    if order.stop is None
                    else min(order.stop, level)
                    if buy
                    else max(order.stop, level)
                )
            if not (last >= order.stop if buy else last <= order.stop):
                return
            order.triggered = True

        if self.params.ssr and not order.rested and self._restricted_short(order, sec):
            floor = round_to_tick(bid + s.tick)
            order.type, order.limit = "LMT", max(order.limit or 0.0, floor)
            order.rested = True  # it can't take the bid: it rests from the start
            order.ssr = True
            return

        if order.type != "LMT":
            self._take(order, sec, None)
        elif not order.rested:
            self._take(order, sec, order.limit)
            order.rested = True
        else:
            crossed = ask <= order.limit if buy else bid >= order.limit
            if not crossed and self.params.passive_fill == "touch":
                crossed = last <= order.limit if buy else last >= order.limit
            if crossed:
                self._fill(order, order.remaining, order.limit, sec)

    def _restricted_short(self, order: Order, sec: int) -> bool:
        """A sell that opens or adds to a short, on a symbol under Rule 201 now."""
        if order.action != "SELL" or self.positions.get(order.symbol, Position()).qty > 0:
            return False
        return self.market.ssr(order.symbol, sec)

    def _take(self, order: Order, sec: int, limit: float | None) -> None:
        """Fill against the visible book, level by level, up to ``limit``."""
        book = self.market.book(order.symbol, sec, rows=10)
        if book is None:
            return
        buy = order.action == "BUY"
        remaining, cost, price = order.remaining, 0.0, None
        for price, size in book[1] if buy else book[0]:
            if limit is not None and (price > limit if buy else price < limit):
                break
            qty = min(remaining, size)
            cost += qty * price
            remaining -= qty
            if not remaining:
                break
        if remaining and limit is None and price is not None:
            cost += remaining * price  # a market order sweeps past the visible levels
            remaining = 0
        filled = order.remaining - remaining
        if filled:
            self._fill(order, filled, round(cost / filled, 4), sec)

    def _fill(self, order: Order, qty: int, price: float, sec: int) -> None:
        p = self.params
        order.value += qty * price
        if (p.fee_plan or costs.PLAN) == "tiered":  # every fill counted as taking liquidity
            sh = order.filled + qty
            total = costs.commission(sh, order.value / sh, plan="tiered")
        else:
            total = min(
                max(p.fee_per_share * (order.filled + qty), p.fee_min),
                p.fee_max_pct * order.value,
            )
        commission = round(total - order.commission, 4)
        order.commission = total
        order.avg = (order.avg * order.filled + price * qty) / (order.filled + qty)
        order.filled += qty
        if order.remaining <= 0:
            order.status = "Filled"
            self.live.pop(order.id, None)

        realized = self._book_fill(order, qty, price, commission, sec)
        self.executions.append(
            {
                "execId": f"sim.{len(self.executions) + 1}",
                "time": datetime.fromtimestamp(sec, UTC).isoformat(),
                "account": "SIM",
                "symbol": order.symbol,
                "secType": "STK",
                "localSymbol": order.symbol,
                "side": "BOT" if order.action == "BUY" else "SLD",
                "shares": float(qty),
                "price": price,
                "orderId": order.id,
                "orderRef": order.ref,
                "permId": order.id,
                "exchange": order.exchange,
                "commission": commission,
                "realizedPNL": realized,
            }
        )

        for other in list(self.live.values()):
            if other.parent_id == order.id:
                other.active = True  # bracket children go live with the entry
            elif order.oca_group and other.oca_group == order.oca_group and other is not order:
                if (order.oca_type or 1) == 1:
                    self._cancel(other)
                else:
                    other.quantity -= qty
                    if other.remaining <= 0:
                        self._cancel(other)

    def _book_fill(
        self, order: Order, qty: int, price: float, commission: float, sec: int
    ) -> float | None:
        """Apply a fill to the position; returns the realized P&L of the part
        that closed (None for a purely opening fill)."""
        symbol, buy = order.symbol, order.action == "BUY"
        pos = self.positions.setdefault(symbol, Position())
        closing = 0 if pos.qty == 0 or (pos.qty > 0) == buy else min(qty, abs(pos.qty))
        opening = qty - closing
        realized = None
        trip = self._open_trips.get(symbol)

        if closing:
            direction = 1 if pos.qty > 0 else -1
            fee = commission * closing / qty
            realized = round((price - pos.avg) * closing * direction - fee, 4)
            pos.realized += realized
            if trip:
                trip.proceeds += price * closing
                trip.closed += closing
                trip.pnl += realized
                trip.fees += fee
                trip.fills += 1
                trip.exit_time, trip.exit_type = float(sec), order.type
            if closing == abs(pos.qty):
                if trip:
                    self.trips.append(self._open_trips.pop(symbol))
                trip = None
                pos.avg = 0.0
            pos.qty += closing * (1 if buy else -1)
        if opening:
            fee = commission * opening / qty
            held = abs(pos.qty)
            # Commission raises a long's cost and lowers a short's proceeds.
            cost = pos.avg * held + price * opening + (fee if buy else -fee)
            pos.qty += opening * (1 if buy else -1)
            pos.avg = cost / abs(pos.qty)
            if trip is None:
                trip = self._open_trips[symbol] = Trip(
                    symbol, 1 if buy else -1, float(sec), order.ref
                )
            trip.cost += price * opening
            trip.opened += opening
            trip.fees += fee
            trip.fills += 1
            trip.shares = max(trip.shares, abs(pos.qty))
        pos.changed = float(sec)
        if pos.qty == 0:
            del self.positions[symbol]
        return realized

    # --- views (the shapes the backend's API returns) ---

    def info(self, order: Order) -> dict:
        return {
            "orderId": order.id,
            "permId": order.id,
            "account": "SIM",
            "symbol": order.symbol,
            "conId": None,
            "secType": "STK",
            "localSymbol": order.symbol,
            "comboLegs": None,
            "action": order.action,
            "orderType": order.type,
            "quantity": float(order.quantity),
            "limitPrice": order.limit,
            "auxPrice": order.trail_amount if order.type == "TRAIL" else order.stop,
            "trailingPercent": order.trail_pct,
            "trailStopPrice": order.stop if order.type == "TRAIL" else None,
            "tif": order.tif,
            "outsideRth": order.outside_rth,
            "parentId": order.parent_id,
            "orderRef": order.ref,
            "ocaGroup": order.oca_group,
            "ocaType": order.oca_type,
            "status": order.status,
            "filled": float(order.filled),
            "remaining": float(max(0, order.remaining)),
            "avgFillPrice": round(order.avg, 4),
            "messages": [],
        }

    def open_orders(self, now: float) -> list[dict]:
        self.advance(now)
        return [self.info(o) for o in self.live.values()]

    def position_rows(self, now: float) -> list[dict]:
        """IB's portfolio prices lag: marketPrice refreshes every
        ``portfolio_refresh`` seconds (and on a fill)."""
        self.advance(now)
        refresh = self.params.portfolio_refresh
        rows = []
        for symbol, pos in self.positions.items():
            seen = max(now // refresh * refresh, pos.changed) if refresh > 0 else now
            price = self.market.last_price(symbol, seen) or pos.avg
            rows.append(
                {
                    "account": "SIM",
                    "symbol": symbol,
                    "secType": "STK",
                    "conId": None,
                    "localSymbol": symbol,
                    "position": pos.qty,
                    "avgCost": round(pos.avg, 6),
                    "marketPrice": price,
                    "marketValue": round(price * pos.qty, 2),
                    "unrealizedPNL": round((price - pos.avg) * pos.qty, 2),
                    "realizedPNL": round(pos.realized, 2),
                }
            )
        return rows

    def executions_today(self, now: float) -> list[dict]:
        self.advance(now)
        today = ny_date(now)
        return [
            e
            for e in self.executions
            if ny_date(datetime.fromisoformat(e["time"]).timestamp()) == today
        ]

    def open_trips(self, now: float) -> list[tuple[Trip, float]]:
        """Round trips still open, with their unrealized P&L at ``now``."""
        out = []
        for symbol, trip in self._open_trips.items():
            pos = self.positions[symbol]
            price = self.market.last_price(symbol, now) or pos.avg
            out.append((trip, round((price - pos.avg) * pos.qty, 2)))
        return out


def trip_row(trip: Trip, unrealized: float | None = None) -> dict:
    """A round trip as a flat report row."""

    def stamp(ts: float) -> str:
        return datetime.fromtimestamp(ts, UTC).isoformat() if ts else ""

    return {
        "symbol": trip.symbol,
        "side": "long" if trip.side > 0 else "short",
        "shares": trip.shares,
        "entry_time": stamp(trip.entry_time),
        "exit_time": stamp(trip.exit_time) if unrealized is None else "",
        "entry_price": round(trip.cost / trip.opened, 4) if trip.opened else 0.0,
        "exit_price": round(trip.proceeds / trip.closed, 4) if trip.closed else 0.0,
        "pnl": round(trip.pnl + (unrealized or 0.0), 2),
        "fees": round(trip.fees, 2),
        "exit_type": trip.exit_type if unrealized is None else "OPEN",
        "minutes": round((trip.exit_time - trip.entry_time) / 60, 1) if trip.exit_time else 0.0,
        "ref": trip.ref,
    }
