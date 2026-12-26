"""Did its forecasts come true? Every study ends in one, also when the agent passes, so its judgement can
be measured long before its few trades say anything. It costs nothing: daily prices from the backend.

A forecast says where the stock goes next to the market, how sure the model is, and over how many trading
days. It runs from the price the model was shown to the close of its last day, dividends included, less what
the market (SPY) did over the same time. What the first reader sorted is followed for ``SORT_DAYS`` days
too: a stock should move more after news it called worth reading than after what it called routine.
"""

import math
import statistics
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any

from agents.account import iso_day, trading_day_after
from agents.journal import Journal
from app.core.market_calendar import NY, close_shifted, is_trading_day
from utils import BackendClient

MARKET = "SPY"
SORT_DAYS = 5
FINAL_AT = time(16, 15)  # the day's bar is complete; moves with an early close
FITS = 0.03  # how far a price may lie outside its own day's bar; further, and a split came since
FITS_EXT = 0.35  # a price from before or after the session, which moves on its own
MIN_DAYS = 10  # days with forecasts before a t is shown


def last_day_over(now: datetime) -> date:
    """The last trading day whose prices are final."""
    day = now.date()
    if now.time() < close_shifted(FINAL_AT, now):
        day -= timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def _span(row: dict) -> tuple[date, date]:
    """Its first and last day."""
    first = datetime.fromtimestamp(row["time"], NY).date()
    return first, trading_day_after(first, row["days"])


class _Unknown(Exception):
    """There is no price to measure it with."""


class _Prices:
    """Daily bars, each stock asked for once."""

    def __init__(self, backend: BackendClient) -> None:
        self.backend = backend
        self.bars: dict[tuple[str, bool], dict[str, dict]] = {}

    async def daily(self, symbol: str, paid: bool) -> dict[str, dict]:
        """By day. ``paid``: with dividends, which shifts the prices before each of them."""
        if (symbol, paid) not in self.bars:
            rows = await self.backend.history(symbol, "1 day", "3 M", use_rth=True, adjusted=paid)
            self.bars[symbol, paid] = {iso_day(row["date"]): row for row in rows}
        return self.bars[symbol, paid]

    async def change(
        self, symbol: str, price: float | None, first: date, last: date, fits: float = FITS
    ) -> float:
        """From ``price`` on the first day to the close of the last one, dividends included."""
        plain, paid = await self.daily(symbol, False), await self.daily(symbol, True)
        day = plain.get(first.isoformat())
        start, end = paid.get(first.isoformat()), paid.get(last.isoformat())
        if not price or not day or not start or not end:
            raise _Unknown(symbol)
        if not day["low"] * (1 - fits) <= price <= day["high"] * (1 + fits):
            raise _Unknown(symbol)
        return day["close"] / price * end["close"] / start["close"] - 1


async def catch_up(journal: Journal, backend: BackendClient, over: date) -> list[dict]:
    """Measure what was said about days up to ``over`` and keep the results. Returns the new ones. One
    without prices (its stock is gone, say) is asked for again next time."""
    scored = {row["run"] for row in journal.all("scores.jsonl")}
    said = [row for row in journal.all("forecasts.jsonl") if row["run"] not in scored]
    due, prices, added = [row for row in said if _span(row)[1] <= over], _Prices(backend), []
    if due and over.isoformat() not in await prices.daily(MARKET, True):
        raise RuntimeError(f"the backend has no daily price of {MARKET} for {over}")
    for row in due:
        first, last = _span(row)
        try:
            market = await prices.change(MARKET, row["market_price"], first, last)
            fits = FITS if row.get("session", "RTH") == "RTH" else FITS_EXT
            stock = await prices.change(row["symbol"], row["price"], first, last, fits)
        except _Unknown:
            continue
        added.append(row | {"last": last.isoformat(), "stock": stock, "market": market})
        journal.score(added[-1])
    return added


# --- what it says ---


STUDY, RELEASE = "study", "release"


def _studies(rows: Sequence[dict], kind: str = STUDY) -> list[dict]:
    return [row for row in rows if row["kind"] == kind]


def _view(rows: Sequence[dict], kind: str = STUDY) -> list[dict]:
    """The forecasts with an opinion: 50% says there is none."""
    return [row for row in _studies(rows, kind) if row["chance"] > 0.5]


def _its_way(row: dict) -> float:
    """How far the stock went next to the market, in the direction it said."""
    return row["side"] * (row["stock"] - row["market"])


def _numbers(rows: Sequence[dict]) -> dict[str, Any]:
    """``mean`` is the mean of the daily means and ``t`` counts days: the forecasts of one day share its
    market, so counting each for itself would make luck look like skill."""
    days: dict[date, list[float]] = {}
    for row in rows:
        days.setdefault(_span(row)[0], []).append(_its_way(row))
    means = [statistics.fmean(values) for values in days.values()]
    mean, t = statistics.fmean(means), None
    if len(means) >= MIN_DAYS and (spread := statistics.stdev(means)) > 0:
        t = mean / (spread / math.sqrt(len(means)))
    true = statistics.fmean(_its_way(row) > 0 for row in rows)
    said = statistics.fmean(row["chance"] for row in rows)
    return {"n": len(rows), "true": true, "said": said, "mean": mean, "t": t}


def in_short(rows: Sequence[dict], kind: str = STUDY) -> str:
    """One line for the log."""
    if not (view := _view(rows, kind)):
        return "None had a view so far"
    x = _numbers(view)
    return (
        f"Of {x['n']} with a view so far, {x['true']:.0%} came true (it said {x['said']:.0%}), "
        f"{x['mean']:+.2%} next to the market"
    )


TABLE = f"{'':<24}{'number':>8}{'came true':>12}{'it said':>10}{'its way':>10}{'t':>7}"


def _lines(groups: dict[str, list[dict]]) -> list[str]:
    """A line of numbers for each group that has any."""
    lines = []
    for name, group in groups.items():
        if group:
            x = _numbers(group)
            t = "" if x["t"] is None else f"{x['t']:.1f}"
            lines.append(
                f"{name:<24}{x['n']:>8}{x['true']:>12.0%}{x['said']:>10.0%}{x['mean']:>+10.2%}{t:>7}"
            )
    return lines


def releases(journal: Journal) -> list[str]:
    """The calls on results releases (``release.py``): from the moment it read one to that day's close."""
    rows = _studies(journal.all("scores.jsonl"), RELEASE)
    if not rows:
        return []
    sides = [r for r in rows if r["said"] == "take_side"]
    gaps = [r | {"side": 1 if r["gap"] > 0 else -1, "chance": 0.5} for r in rows]
    groups = {
        "took a side": sides,
        "  more than 60% sure": [r for r in sides if r["chance"] > 0.6],
        "  up": [r for r in sides if r["side"] > 0],
        "  down": [r for r in sides if r["side"] < 0],
        "  before / after hours": [r for r in sides if r.get("session") == "EXT"],
        "stayed out, best guess": [r for r in rows if r["said"] == "stay_out"],
        "the gap goes on": gaps,
    }
    return [
        f"Results releases read: {len(rows)}. Until the first close after the release:",
        "",
        TABLE,
        *_lines(groups),
        "",
        "A side pays for its trading from about 54% on. 'The gap goes on' is what no reading at all gives.",
    ]


def report(journal: Journal, over: date) -> list[str]:
    """All that is known, as lines of text. ``over``: ``last_day_over``."""
    rows = journal.all("scores.jsonl")
    scored = {row["run"] for row in rows}
    left = [r for r in _studies(journal.all("forecasts.jsonl")) if r["run"] not in scored]
    running = sum(_span(row)[1] > over for row in left)
    view = _view(rows)
    lines = [
        f"Forecasts that ended: {len(_studies(rows))}, with a view: {len(view)}. Still running: "
        f"{running}. No prices found: {len(left) - running}."
    ]
    groups = {
        "with a view": view,
        "  it opened a position": [r for r in view if r["said"] == "open_position"],
        "  up to 55% sure": [r for r in view if r["chance"] <= 0.55],
        "  up to 60%": [r for r in view if 0.55 < r["chance"] <= 0.6],
        "  more than 60%": [r for r in view if r["chance"] > 0.6],
    }
    if view:
        lines += ["", TABLE, *_lines(groups)]
        lines += [
            "",
            f"Its way: how far the stock went next to {MARKET} in the direction it said, before a trade's",
            f"costs of about 0.2%. t: from {MIN_DAYS} days on; under 2 it can be luck.",
        ]
    looks = [row for row in rows if row["kind"] == "sort"]
    if looks:
        lines += ["", f"First look, how far the stock was from the market {SORT_DAYS} days later:"]
    for word in ("worth_reading", "routine"):
        far = [abs(r["stock"] - r["market"]) / r["day_range"] for r in looks if r["said"] == word]
        if far:
            lines.append(
                f"  {word.replace('_', ' '):<14} {statistics.fmean(far):.1f} daily ranges ({len(far)})"
            )
    return lines
