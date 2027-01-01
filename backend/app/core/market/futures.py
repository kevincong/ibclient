"""Futures markets: what IB doesn't say about them, and which contract to hold on a day.

IB's contract details give each contract's expiry, multiplier, minimum tick, trading class and
exchange (``contracts.future_chain``). This module holds only what they lack: the sector, whether
the contract is settled in cash or by delivery, the contract months worth holding, and the roll
rule. ``active_contract`` is the one place that decides which contract is held: the backend, the
backtest and the data builder all call it, so they roll on the same day.

Expiries and roll days are never written down: they come from IB's details and the rule here, so
no date in this file goes stale (tests run with the clock 45 days ahead, clock-ahead.yml).

Sizes, delivery and months were checked against IB's contract details on 2026-12-27 (paper
account): MES 5, M2K 5, MNQ 2, 10Y / 2YY 1000 (quoted in yield), MGC 10, micro silver (IB symbol
SI, trading class SIL) 1000, MCL 100, M6E 12500, M6A 10000, M6B 6250, MHG 2500, MBT 0.1.
Delivery types are CME's product specs as remembered, not something IB reports: the ones marked
``check`` must be read off CME before an order is sent for them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.core import market_calendar

# CME contract month codes (an IB localSymbol such as MESH7 carries one)
MONTH_CODES = "FGHJKMNQUVXZ"
QUARTERLY = "HMUZ"


@dataclass(frozen=True)
class Market:
    root: str  # our name for the market, the micro's usual ticker
    symbol: str  # IB's symbol (micro silver: SI)
    exchange: str
    trading_class: str
    sector: str
    delivery: str  # "cash", "physical" or "check" (not confirmed)
    months: str  # contract month codes held; others are skipped (gold lists every month)
    roll_days: int  # business days before the roll anchor
    roll_anchor: str  # "expiry" (last trade date) or "notice" (first notice day, physical)
    proxy: str  # the full-size contract whose longer history stands in for it
    core: bool  # in the plan's nine core markets
    yield_quoted: bool = False  # 10Y / 2YY: price is a yield, a long gains when yields rise


MARKETS: dict[str, Market] = {
    m.root: m
    for m in (
        Market("MES", "MES", "CME", "MES", "equity", "cash", QUARTERLY, 5, "expiry", "ES", True),
        Market("M2K", "M2K", "CME", "M2K", "equity", "cash", QUARTERLY, 5, "expiry", "RTY", True),
        Market("MNQ", "MNQ", "CME", "MNQ", "equity", "cash", QUARTERLY, 5, "expiry", "NQ", False),
        Market(
            "10Y", "10Y", "CBOT", "10Y", "rates", "cash", MONTH_CODES, 5, "expiry", "ZN", True, True
        ),
        Market(
            "2YY", "2YY", "CBOT", "2YY", "rates", "cash", MONTH_CODES, 5, "expiry", "ZT", True, True
        ),
        Market(
            "MGC", "MGC", "COMEX", "MGC", "metals", "physical", "GJMQVZ", 3, "notice", "GC", True
        ),
        Market("SIL", "SI", "COMEX", "SIL", "metals", "physical", "HKNUZ", 3, "notice", "SI", True),
        Market(
            "MCL", "MCL", "NYMEX", "MCL", "energy", "cash", MONTH_CODES, 5, "expiry", "CL", True
        ),
        Market("M6E", "M6E", "CME", "M6E", "currency", "check", QUARTERLY, 5, "expiry", "6E", True),
        Market("M6A", "M6A", "CME", "M6A", "currency", "check", QUARTERLY, 5, "expiry", "6A", True),
        Market(
            "M6B", "M6B", "CME", "M6B", "currency", "check", QUARTERLY, 5, "expiry", "6B", False
        ),
        # MHG's March contract ends in February (IB, 12-27): anchored on that last trade date
        Market("MHG", "MHG", "COMEX", "MHG", "metals", "check", "HKNUZ", 3, "expiry", "HG", False),
        Market(
            "MBT", "MBT", "CME", "MBT", "crypto", "cash", MONTH_CODES, 3, "expiry", "BTC", False
        ),
    )
}


@dataclass(frozen=True)
class FutureContract:
    """One dated contract, as IB's details describe it."""

    con_id: int
    root: str
    local_symbol: str
    expiry: date  # last trade date
    multiplier: float
    min_tick: float
    exchange: str
    trading_class: str

    @property
    def month_code(self) -> str:
        """The contract month's code, from IB's local symbol (MESH7 -> H)."""
        return self.local_symbol[-2] if len(self.local_symbol) >= 2 else ""

    def as_dict(self) -> dict:
        return {
            "conId": self.con_id,
            "root": self.root,
            "localSymbol": self.local_symbol,
            "expiry": self.expiry.isoformat(),
            "multiplier": self.multiplier,
            "minTick": self.min_tick,
            "exchange": self.exchange,
            "tradingClass": self.trading_class,
        }


def market(root: str) -> Market | None:
    return MARKETS.get(root.upper())


def is_business_day(d: date) -> bool:
    """A weekday the NYSE calendar keeps open. CME's holidays are close to the exchange's, but
    not the same on every day (CME trades shortened sessions on some NYSE holidays): good
    enough to count days back to a roll, never to say whether an order can trade."""
    return market_calendar.is_trading_day(d)


def business_days_before(d: date, n: int) -> date:
    """The day n business days before ``d`` (``d`` itself need not be one)."""
    out = d
    while n > 0:
        out -= timedelta(days=1)
        if is_business_day(out):
            n -= 1
    return out


def contract_month(contract: FutureContract) -> date:
    """The first day of the contract's delivery month: its month code with the expiry's year
    (a code before the expiry's month, e.g. a January contract expiring in late December, is
    the next year's); the expiry's own month when the local symbol carries no code."""
    code = contract.month_code
    if code not in MONTH_CODES or not code:
        return contract.expiry.replace(day=1)
    month = MONTH_CODES.index(code) + 1
    year = contract.expiry.year + (1 if month < contract.expiry.month - 6 else 0)
    return date(year, month, 1)


def first_notice(contract: FutureContract) -> date:
    """COMEX metals' first notice day: the last business day of the month before the contract
    month."""
    d = contract_month(contract) - timedelta(days=1)
    while not is_business_day(d):
        d -= timedelta(days=1)
    return d


def roll_day(m: Market, contract: FutureContract) -> date:
    """The day the position moves out of ``contract``: from this day on the next one is held.
    Never later than its anchor allows, and never past the last trade date, whatever the anchor."""
    anchor = contract.expiry
    if m.roll_anchor == "notice":
        anchor = min(anchor, first_notice(contract))
    return business_days_before(anchor, m.roll_days)


def holdable(m: Market, chain: list[FutureContract]) -> list[FutureContract]:
    """The contracts of the months the market holds, by expiry."""
    return sorted((c for c in chain if c.month_code in m.months), key=lambda c: c.expiry)


def active_contract(
    m: Market, chain: list[FutureContract], today: date
) -> tuple[FutureContract | None, FutureContract | None]:
    """(contract to hold today, the one after it). The held one is the first holdable contract
    whose roll day is still ahead: on its roll day the next one is held. (None, None) when the
    chain lists none; the second is None when IB lists nothing after the first."""
    live = [c for c in holdable(m, chain) if roll_day(m, c) > today]
    if not live:
        return None, None
    return live[0], live[1] if len(live) > 1 else None


# --- CME Globex hours (equity, rates, metals, energy, currencies alike, New York time) ---
GLOBEX_DAILY_HALT = (time(17, 0), time(18, 0))


def globex_open(at: datetime) -> bool:
    """Is CME Globex trading at ``at`` (New York time)? Sunday 18:00 to Friday 17:00, with the
    daily 17:00-18:00 halt, closed from 17:00 the evening before an NYSE full holiday to 18:00
    on it. An approximation: CME keeps shortened sessions on some of those days, and an algo
    that trades in a mid-morning weekday window needs no more."""
    t = at.time()
    d = at.date()
    wd = d.weekday()  # Mon 0 .. Sun 6
    if wd == 5:
        return False
    if wd == 6:
        return t >= GLOBEX_DAILY_HALT[1] and is_business_day(d + timedelta(days=1))
    if GLOBEX_DAILY_HALT[0] <= t < GLOBEX_DAILY_HALT[1]:
        return False
    if t >= GLOBEX_DAILY_HALT[1]:  # the evening session belongs to the next trading day
        return wd < 4 and is_business_day(d + timedelta(days=1))
    return is_business_day(d)
