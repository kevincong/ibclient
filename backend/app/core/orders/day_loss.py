"""The most the whole account may lose in a day: 3% of its value (``IB_DAY_LOSS_PCT``, 0 = off).

Past it a live account opens nothing new until the next trading day: market, limit, on-close, bracket,
quick and option orders pass only as far as they reduce what is held. Closes and stops always pass. A
paper account is only told (``/health`` ``day_loss``, the dashboard, Discord) unless
``IB_DAY_LOSS_BLOCK_PAPER=1``. Nothing is ever sold by it.

The loss is IB's daily P&L, open positions included. It counts once it has lasted ``HOLD_S``: IB's figure
is off by hundreds for some seconds after a fill (2026-12-11: -2,017 for a real -827). The day it was
passed is kept in ``logs/day_loss.json``, so it outlives a restart, and the MCP servers, which send orders
through their own IB session, read the same file.
"""

import json
import logging
import os
from datetime import date, datetime, timedelta

from app.core import clock, paths
from app.core.errors import DayLossError
from app.core.ib.ib_connection import account_mode
from app.core.ib.ib_numbers import num
from app.core.market_calendar import is_trading_day, now_ny

log = logging.getLogger(__name__)

LIMIT_PCT = float(os.environ.get("IB_DAY_LOSS_PCT", "3"))
# A paper account opens nothing new either: to try the block before a live account depends on it.
ON_PAPER = os.environ.get("IB_DAY_LOSS_BLOCK_PAPER", "0") == "1"
HOLD_S = 60.0
# IB's daily P&L turns to the next trading day in the evening (2026-12-23: between 19:11 and 20:18).
NEXT_DAY_AFTER = timedelta(hours=3, minutes=30)  # 20:30
PATH = paths.SERVER_LOGS / "day_loss.json"


def trading_day(now: datetime) -> date:
    """The day IB's daily P&L belongs to at ``now``."""
    day = (now + NEXT_DAY_AFTER).date()
    while not is_trading_day(day):
        day += timedelta(days=1)
    return day


def hit_today() -> dict | None:
    """When and how the limit was passed on this trading day; None if it wasn't."""
    if LIMIT_PCT <= 0:
        return None
    try:
        hit = json.loads(PATH.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.error("day loss limit: %s can't be read (%s)", PATH.name, e)
        return (
            _watch.hit if _watch.hit and _watch.hit["day"] == str(trading_day(now_ny())) else None
        )
    return hit if hit.get("day") == str(trading_day(now_ny())) else None


def _blocks(mode: str | None) -> bool:
    """An account whose kind isn't known counts as a live one."""
    return mode != "paper_trading" or ON_PAPER


def refuse_new(ib, orders: list[tuple]) -> None:
    """Raise when the limit was passed on a live account and one of ``orders`` (contract, action,
    quantity) would do more than reduce what is held of that contract."""
    hit = hit_today()
    if hit is None or not _blocks(account_mode(ib.managedAccounts())):
        return
    held: dict[int, float] = {}
    for p in ib.positions():
        held[p.contract.conId] = held.get(p.contract.conId, 0.0) + (num(p.position) or 0.0)
    for contract, action, quantity in orders:
        now = held.get(contract.conId, 0.0)
        if quantity > (now if action == "SELL" else -now):
            raise DayLossError(
                f"The account lost {-hit['daily']:,.0f} {hit['currency']} today, past its limit of "
                f"{hit['limit']:,.0f} ({LIMIT_PCT:g}% of its value): nothing new is opened until the next "
                "trading day. Closes and stops work"
            )


class Watch:
    """Follows IB's daily P&L against the limit; fed every few seconds by ``services/orders/day_loss_watch``."""

    def __init__(self) -> None:
        self.now: dict | None = None  # the account nearest its limit, as last read
        self.hit: dict | None = None
        self._over_since: float | None = None
        self._day: date | None = None
        self._old_figure = False  # the day has turned, IB's figure perhaps not yet

    def update(self, pnl: list[dict], summary: list[dict]) -> None:
        worth = {r["account"]: r for r in summary if r["tag"] == "NetLiquidation"}
        read = []
        for r in pnl:
            w = worth.get(r["account"])
            if r["dailyPnL"] is None or w is None or w["value"] - r["dailyPnL"] <= 0:
                continue
            limit = LIMIT_PCT / 100 * (w["value"] - r["dailyPnL"])  # of what the day began with
            read.append({"daily": r["dailyPnL"], "limit": limit, "currency": w["currency"]})
        if not read:
            return  # unknown is neither over the limit nor under it
        self.now = min(read, key=lambda x: x["daily"] / x["limit"])
        over = self.now["daily"] <= -self.now["limit"]
        day = trading_day(now_ny())
        if day != self._day:
            self._old_figure = self._day is not None and over
            self._day, self._over_since = day, None
        if not over:
            self._over_since, self._old_figure = None, False
            return
        if self._old_figure or hit_today():
            return
        if self._over_since is None:
            self._over_since = clock.monotonic()
        elif clock.monotonic() - self._over_since >= HOLD_S:
            self._keep({"day": str(day), "at": now_ny().isoformat(timespec="seconds"), **self.now})

    def _keep(self, hit: dict) -> None:
        self.hit = hit
        log.warning("the account's day loss limit was passed: %s", hit)
        try:
            PATH.parent.mkdir(exist_ok=True)
            part = PATH.with_suffix(".tmp")
            part.write_text(json.dumps(hit))
            part.replace(PATH)
        except OSError as e:
            log.error("day loss limit: %s can't be written (%s)", PATH.name, e)


_watch = Watch()
update = _watch.update


def status(mode: str | None) -> dict | None:
    """For ``/health``: the limit, the day so far and what passing it does. None when it is off."""
    if LIMIT_PCT <= 0:
        return None
    hit = hit_today()
    return {
        "limit_pct": LIMIT_PCT,
        **(_watch.now or {"daily": None, "limit": None, "currency": None}),
        "hit_at": hit["at"] if hit else None,
        "blocks": hit is not None and _blocks(mode),
    }
