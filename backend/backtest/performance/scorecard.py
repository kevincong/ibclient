"""One paper day, every algo: its real round trips after commissions against
the expectation written down before its paper run.

``python -m backtest scorecard`` (after the close, or any time) first saves the
backend's ``/orders/executions`` in ``backtest/data/executions/<day>.json``,
merged by ``execId``, because IB keeps today's fills only. Round trips are then
built from every saved day, so a position opened on one day and closed on
another is one trade on the day it closed, not a fresh short. Days are New York
dates: an overnight fill at 21:00 belongs to that evening.

Fills carry the algo's ``orderRef``. A fill without one (a close by hand from
the dashboard, the Claude app or TWS) is matched the way the ownership ledger
does it: it trades against shares held by hand first, and what is left closes
the algo's lot. Such trades count in the algo's totals and checks (leaving them
out would hide whichever trades a person chose to cut) and are reported as
closed by hand.

Option trades count too, a spread as one trade (``reconcile.round_trips``). Not covered: an option leg
closed by hand is not matched to the algo's lot, and one that expires or is assigned has no fill, so
both stay listed as open.

Test fills are left out: an end-to-end test of an algo's order path on paper
trades under that algo's tag, but isn't one of its trades. ``excluded.json`` in
the same folder lists them as ``[{"execId": ..., "reason": ...}]``; each algo's
row reports how many of its fills were left out.

A day saved before its last session ended (20:00, 17:00 on an early close) is
incomplete: the fills after the save are lost, since IB keeps today's only.
A lot still open at the end of such a day may have been closed in the missing
window, and pairing a later day's fills with it misprices both (11-25's SOXL
lot made soxl's 11-27 read +163 instead of +47). Those lots are dropped from
the algo's trades and reported (``dropped``). The save time of each day is kept
in ``saved.json`` (the file's modification time for days saved before it).

TWS's figure for the day is another one: in the account's currency, with every
trade and the move of the open positions. ``account.json`` keeps it per day, and
the report says how the two fit together.
"""

import contextlib
import json
import os
import re
from datetime import date, datetime, time, timedelta

from app.core import algo_versions
from app.core.market_calendar import (
    EARLY_CLOSES,
    EARLY_EXT_POST_CLOSE,
    EXT_POST_CLOSE,
    NY,
    is_trading_day,
)
from app.core.orders import stop_fills
from app.core.orders.order_tags import ALGO_PREFIX
from app.core.private_algos import REGISTRY
from backtest import DATA_DIR
from backtest.performance.reconcile import EXPECTATIONS, _when, check, round_trips

EXECUTIONS_DIR = os.path.join(DATA_DIR, "executions")
PREFIX = ALGO_PREFIX
EXCLUDED = "excluded.json"
SAVED = "saved.json"
ACCOUNT = "account.json"
SETTLE = timedelta(minutes=1)
_DAY_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$")


def ny_day(text: str) -> str:
    return str(_when(text).astimezone(NY).date())


def _path(folder: str, day: str) -> str:
    return os.path.join(folder, f"{day}.json")


def load(folder: str, day: str) -> list[dict]:
    try:
        with open(_path(folder, day)) as f:
            return json.load(f)
    except FileNotFoundError:
        return []


ARRIVAL_FIELDS = ("arrivalBid", "arrivalAsk", "arrivalAgeS", "arrivalSource")
STOP_FIELDS = ("stopOrderType", "stopPrice", "stopBid", "stopAsk", "stopQuoteAgeS")


def save(folder: str, executions: list[dict]) -> dict[str, int]:
    """Merge executions into their day's file; returns {day: fills in file}.
    A row already saved is replaced only by one that knows its commission
    (IB reports commissions a moment after the fill). A saved arrival quote,
    and a stop fill's stop fields, survive a later save without them (the backend
    restarted in between)."""
    by_day: dict[str, list[dict]] = {}
    for e in executions:
        by_day.setdefault(ny_day(e["time"]), []).append(e)
    out = {}
    for day, rows in by_day.items():
        kept = {e["execId"]: e for e in load(folder, day)}
        for e in rows:
            old = kept.get(e["execId"])
            if old is None or old.get("commission") is None or e.get("commission") is not None:
                if (
                    old is not None
                    and e.get("arrivalBid") is None
                    and old.get("arrivalBid") is not None
                ):
                    # a backend restart forgets arrivals: keep the one saved before it
                    e = e | {k: old.get(k) for k in ARRIVAL_FIELDS}
                if old is not None and (
                    (e.get("stopOrderType") is None and old.get("stopOrderType") is not None)
                    or (e.get("stopBid") is None and old.get("stopBid") is not None)
                ):
                    # the same for a stop fill, and a re-recorded one that lost its quote (12-08)
                    e = e | {k: old.get(k) for k in STOP_FIELDS}
                kept[e["execId"]] = e
        for k, e in kept.items():
            if e.get("stopOrderType") is not None and not stop_fills.is_stop_type(
                e["stopOrderType"]
            ):
                kept[k] = e | dict.fromkeys(
                    STOP_FIELDS
                )  # saved before 12-07's fix: a limit or market fill
        rows = sorted(kept.values(), key=lambda e: (_when(e["time"]), e["execId"]))
        os.makedirs(folder, exist_ok=True)
        tmp = _path(folder, day) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(rows, f, indent=1)
        os.replace(tmp, _path(folder, day))
        out[day] = len(rows)
    if out:
        now = datetime.now(NY).isoformat(timespec="seconds")
        _write(folder, SAVED, {**_saved_at(folder), **{day: now for day in out}})
    return out


def _read(folder: str, name: str) -> dict:
    try:
        with open(os.path.join(folder, name)) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _saved_at(folder: str) -> dict[str, str]:
    return _read(folder, SAVED)


def last_session_end(day: str) -> datetime | None:
    """When the day's last session the algos trade in (after-hours) ends;
    None on a non-trading day."""
    d = date.fromisoformat(day)
    if not is_trading_day(d):
        return None
    end: time = EARLY_EXT_POST_CLOSE if d in EARLY_CLOSES else EXT_POST_CLOSE
    return datetime.combine(d, end, NY)


def incomplete_days(folder: str, days: list[str]) -> list[str]:
    """Saved days whose last save came before their last session ended."""
    stamps = _saved_at(folder)
    learned = {}
    out = []
    for day in days:
        end = last_session_end(day)
        if end is None:
            continue
        if day in stamps:
            saved = datetime.fromisoformat(stamps[day])
        elif not os.path.exists(_path(folder, day)):
            continue  # not saved yet (live fills only)
        else:
            # A day saved before saved.json existed: its file time, recorded
            # once, because a copy or restore of the folder resets file times
            # and would make an early save look complete.
            saved = datetime.fromtimestamp(os.path.getmtime(_path(folder, day)), NY)
            learned[day] = saved.isoformat(timespec="seconds")
        if saved < end:
            out.append(day)
    if learned:
        _write(folder, SAVED, {**stamps, **learned})
    return out


def _write(folder: str, name: str, data: dict) -> None:
    """A file beside the days' fills. A folder that can't be written goes without it."""
    tmp = os.path.join(folder, name) + ".tmp"
    with contextlib.suppress(OSError):
        os.makedirs(folder, exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, os.path.join(folder, name))


def account_today(
    pnl: list[dict], summary: list[dict], fills: list[dict], now: datetime
) -> dict | None:
    """The day as TWS shows it, from ``/account/pnl`` and ``/account/profile``: in the account's
    currency, every closed trade and the open positions' move included. None when IB hasn't said;
    once the day's last session has ended, when IB's figures turn to the next trading day's
    (2026-12-23: between 19:11 and 20:18); and within a minute of one of ``fills``
    (``/orders/executions``), when they are off by hundreds for some seconds."""
    end = last_session_end(str(now.date()))
    if end is None or now >= end or any(now - _when(f["time"]) < SETTLE for f in fills):
        return None
    worth = [r for r in summary if r["tag"] == "NetLiquidation"]
    currencies = {r["currency"] for r in worth}
    if not pnl or len(currencies) != 1 or any(r["dailyPnL"] is None for r in pnl):
        return None
    base = currencies.pop()
    rates = [r["value"] for r in summary if (r["tag"], r["currency"]) == ("ExchangeRate", "USD")]
    rate = 1.0 if base == "USD" else rates[0] if rates else 0.0
    if not rate:
        return None
    daily = sum(r["dailyPnL"] for r in pnl)
    closed = sum(r["realizedPnL"] or 0.0 for r in pnl)
    return {
        "base": base,
        "daily": round(daily, 2),
        "daily_usd": round(daily / rate, 2),
        "closed_usd": round(closed / rate, 2),
        "rest_usd": round((daily - closed) / rate, 2),
        "value_usd": round(sum(r["value"] for r in worth) / rate, 2),  # the calendar's percentages
    }


def account_line(a: dict) -> str:
    """How TWS's figure and the scorecard's total (USD, closed trades only) fit together."""
    usd = "" if a["base"] == "USD" else f" = {a['daily_usd']:+,.2f} USD"
    return (
        f"{a['daily']:+,.2f} {a['base']}{usd}: closed trades {a['closed_usd']:+,.2f} (test and manual "
        f"ones too), the rest, mostly open positions, {a['rest_usd']:+,.2f}"
    )


def load_account(folder: str, day: str) -> dict | None:
    """The day's figures as last saved; ``later``: how many of its fills came after them."""
    if (account := _read(folder, ACCOUNT).get(day)) is None:
        return None
    at = datetime.fromisoformat(account["at"])
    return account | {"later": sum(_when(f["time"]) > at for f in load(folder, day))}


def save_account(folder: str, account: dict, now: datetime) -> None:
    at = now.isoformat(timespec="seconds")
    _write(folder, ACCOUNT, _read(folder, ACCOUNT) | {str(now.date()): {"at": at, **account}})


def drop_open_lots(fills: list[dict], day: str) -> tuple[list[dict], list[dict]]:
    """Remove the lots still open at the end of ``day`` (per symbol and
    orderRef, the latest fills on the side of the open position, FIFO as the
    trips are built); returns (kept fills, dropped lots)."""
    net: dict[tuple[str, str], float] = {}
    for e in fills:
        if ny_day(e["time"]) > day or e.get("secType", "STK") != "STK":
            continue
        sign = 1 if str(e["side"]).upper() in ("BOT", "BUY") else -1
        key = (e["symbol"], e.get("orderRef") or "")
        net[key] = net.get(key, 0.0) + sign * float(e["shares"])
    kept = list(fills)
    dropped = []
    for (symbol, ref), left in net.items():
        if abs(left) < 1e-9 or not ref.startswith(PREFIX):
            continue
        sign = 1 if left > 0 else -1
        later = [
            e
            for e in fills
            if ny_day(e["time"]) > day
            and e["symbol"] == symbol
            and (e.get("orderRef") or "") == ref
        ]
        # Only when the algo's next fill opens the same side again: none of the
        # algos adds to a position, so the old lot was closed in the gap. A lot
        # that is still held (a multi-day hold) is closed by its next fill.
        if not later or (1 if str(later[0]["side"]).upper() in ("BOT", "BUY") else -1) != sign:
            continue
        need = abs(left)
        for i in range(len(kept) - 1, -1, -1):
            e = kept[i]
            if need <= 1e-9:
                break
            if (
                e["symbol"] != symbol
                or (e.get("orderRef") or "") != ref
                or ny_day(e["time"]) > day
                or (1 if str(e["side"]).upper() in ("BOT", "BUY") else -1) != sign
            ):
                continue
            qty = min(need, float(e["shares"]))
            need -= qty
            dropped.append({"symbol": symbol, "orderRef": ref, "shares": sign * qty, "day": day,
                            "time": e["time"], "price": e.get("price")})  # fmt: skip
            if qty >= float(e["shares"]) - 1e-9:
                kept.pop(i)
            else:
                part = {**e, "shares": float(e["shares"]) - qty}
                if e.get("commission") is not None:
                    part["commission"] = (
                        float(e["commission"]) * part["shares"] / float(e["shares"])
                    )
                kept[i] = part
    return kept, dropped


def saved_days(folder: str, upto: str) -> list[str]:
    if not os.path.isdir(folder):
        return []
    return sorted(f[:-5] for f in os.listdir(folder) if _DAY_FILE.match(f) and f[:-5] <= upto)


def load_excluded(folder: str) -> dict[str, str]:
    """execId -> reason, from ``excluded.json`` (none if the file is missing)."""
    try:
        with open(os.path.join(folder, EXCLUDED)) as f:
            return {str(r["execId"]): str(r.get("reason") or "") for r in json.load(f)}
    except FileNotFoundError:
        return {}


def drop_excluded(executions: list[dict], folder: str) -> tuple[list[dict], int]:
    """(the executions without the e2e test fills in ``excluded.json``, how many were dropped)."""
    excluded = load_excluded(folder)
    kept = [e for e in executions if str(e.get("execId")) not in excluded]
    return kept, len(executions) - len(kept)


def attribute_hand_closes(fills: list[dict]) -> list[dict]:
    """The fills, plus a copy under the algo's orderRef (``by_hand``) of each
    part of a fill by hand that closed an algo's shares. Positions opened
    before the first saved day aren't known."""
    algo_net: dict[tuple[str, str], float] = {}  # (symbol, orderRef) -> signed shares
    hand_net: dict[str, float] = {}
    out = []
    for e in sorted(fills, key=lambda e: (_when(e["time"]), e["execId"])):
        out.append(e)
        if e.get("secType", "STK") != "STK":
            continue
        symbol, ref, shares = e["symbol"], e.get("orderRef") or "", float(e["shares"])
        sign = 1 if str(e["side"]).upper() in ("BOT", "BUY") else -1
        if ref.startswith(PREFIX):
            key = (symbol, ref)
            algo_net[key] = algo_net.get(key, 0.0) + sign * shares
            continue
        left = shares - min(shares, max(0.0, -sign * hand_net.get(symbol, 0.0)))
        taken = 0.0
        for key, net in algo_net.items():
            qty = min(left, max(0.0, -sign * net)) if key[0] == symbol else 0.0
            if qty <= 1e-9:
                continue
            algo_net[key] += sign * qty
            left -= qty
            part = {
                **e,
                "orderRef": key[1],
                "orderId": f"{e.get('orderId')}:{key[1]}",
                "shares": qty,
                "by_hand": True,
            }
            if e.get("commission") is not None:
                part["commission"] = float(e["commission"]) * qty / shares
            out.append(part)
            taken += qty
        hand_net[symbol] = hand_net.get(symbol, 0.0) + sign * (shares - taken)
    return out


def load_fills(
    folder: str, day: str, live: list[dict] | None = None
) -> tuple[list[str], list[dict], list[dict]]:
    """(days, fills, left_out): every saved fill up to ``day`` (plus ``live``
    ones not saved yet), keyed by permId, split into the ones that count and
    the e2e test fills listed in ``excluded.json``."""
    days = saved_days(folder, day)
    rows = {d: load(folder, d) for d in days}
    if live:
        have = {e.get("execId") for e in rows.get(day, [])}
        extra = [e for e in live if ny_day(e["time"]) == day and e.get("execId") not in have]
        if extra:
            rows.setdefault(day, []).extend(extra)
            days = sorted(set(days) | {day})
    excluded = load_excluded(folder)
    fills, left_out = [], []
    for d in days:
        for e in rows[d]:
            # permId is unique for good; an orderId can come back after a restart.
            e = {**e, "orderId": e.get("permId") or e.get("orderId")}
            (left_out if str(e.get("execId")) in excluded else fills).append(e)
    return days, fills, left_out


def _trades(folder: str, day: str, live: list[dict] | None = None):
    """Every saved fill up to ``day`` paired into each algo's round trips:
    (days, fills, left_out, incomplete days, dropped lots, {algo: (closed, open)})."""
    days, fills, left_out = load_fills(folder, day, live)
    # Hand closes first: they are part of an algo's lot, so a lot closed by
    # hand is not open at a gap.
    fills = sorted(attribute_hand_closes(fills), key=lambda e: (_when(e["time"]), e["execId"]))
    gaps = [d for d in incomplete_days(folder, days) if d < day]  # today may still be trading
    dropped: list[dict] = []
    for d in gaps:
        fills, lots = drop_open_lots(fills, d)
        dropped += lots
    refs = {e.get("orderRef") or "" for e in fills + left_out}
    algos = sorted({r[len(PREFIX) :] for r in refs if r.startswith(PREFIX)} | set(EXPECTATIONS))
    if REGISTRY.only:  # no shipped algo's results beside the private ones, nor a test script's
        algos = [a for a in algos if a in {e["key"] for e in REGISTRY.entries}]
    trades = {algo: round_trips(fills, PREFIX + algo) for algo in algos}
    return days, fills, left_out, gaps, dropped, trades


def window(folder: str, day: str, n: int) -> tuple[list[str], list[dict]]:
    """Per algo over the last ``n`` saved days up to ``day``: the closed trades
    (a trade belongs to the day it closed, as in the daily scorecard), net as
    billed, fees, net at Tiered and at Fixed, net per trade, the days it
    closed a trade and how many of them were positive, its worst day, and
    what it holds at the end."""
    days = saved_days(folder, day)[-n:]
    _, _, _, gaps, _, trades = _trades(folder, day)
    out = []
    for algo, (closed, still_open) in trades.items():
        t = [x for x in closed if ny_day(x["exit_time"]) in days]
        by_day: dict[str, float] = {}
        for x in t:
            d = ny_day(x["exit_time"])
            by_day[d] = by_day.get(d, 0.0) + x["pnl"]
        net = sum(x["pnl"] for x in t)
        out.append(
            {
                "algo": algo,
                "trades": len(t),
                "net": round(net, 2),
                "fees": round(sum(x["fees"] for x in t), 2),
                "net_tiered": round(sum(x.get("pnl_tiered", x["pnl"]) for x in t), 2),
                "net_fixed": round(sum(x.get("pnl_fixed", x["pnl"]) for x in t), 2),
                "per_trade": round(net / len(t), 2) if t else None,
                "active_days": len(by_day),
                "positive_days": sum(1 for v in by_day.values() if v > 0),
                "worst_day": min(by_day.items(), key=lambda kv: kv[1]) if by_day else None,
                "by_hand": sum(1 for x in t if x["by_hand"]),
                "open": still_open,
                "incomplete_days": [d for d in gaps if d in days],
            }
        )
    out.sort(key=lambda r: r["net"], reverse=True)
    return days, out


def format_window(days: list[str], rows: list[dict]) -> str:
    if not days:
        return "paper scorecard window: no saved days"
    lines = [
        f"paper scorecard {days[0]}..{days[-1]} ({len(days)} saved day(s); net of commissions, USD;"
        " a trade counts on the day it closed)",
        f"  {'algo':<22}{'trades':>7}{'net':>10}{'fees':>9}{'tiered':>10}{'/trade':>8}"
        f"{'+days':>7}  {'worst day':<18}{'open':>5}",
    ]
    for r in rows:
        worst = f"{r['worst_day'][0][5:]} {r['worst_day'][1]:+.2f}" if r["worst_day"] else "-"
        per = f"{r['per_trade']:+.2f}" if r["per_trade"] is not None else "-"
        lines.append(
            f"  {r['algo']:<22}{r['trades']:>7}{r['net']:>+10.2f}{r['fees']:>9.2f}"
            f"{r['net_tiered']:>+10.2f}{per:>8}{r['positive_days']:>3}/{r['active_days']:<3}"
            f"  {worst:<18}{len(r['open']):>5}"
            + (f"  ({r['by_hand']} closed by hand)" if r["by_hand"] else "")
        )
    lines.append(
        f"  {'total':<22}{sum(r['trades'] for r in rows):>7}{sum(r['net'] for r in rows):>+10.2f}"
        f"{sum(r['fees'] for r in rows):>9.2f}{sum(r['net_tiered'] for r in rows):>+10.2f}"
    )
    lines.append(
        "  net = as billed (paper bills IBKR Fixed); tiered = the same trades re-priced at Tiered,"
        " the live plan; +days = positive / days with a closed trade; open = lots held at the end"
    )
    gaps = sorted({d for r in rows for d in r["incomplete_days"]})
    if gaps:
        lines.append(
            f"  NOTE    saved before the after-hours close (later fills lost): {', '.join(gaps)}"
        )
    return "\n".join(lines)


def closed_trades(folder: str) -> dict[str, list[dict]]:
    """Every algo's closed trades over all saved days."""
    days = saved_days(folder, "9999-12-31")
    return {k: closed for k, (closed, _) in _trades(folder, days[-1])[5].items()} if days else {}


def open_results(
    still_open: list[dict], marks: dict[str, tuple[float, float]]
) -> tuple[int, float]:
    """(positions, net) of an algo's open lots at the account's prices, before the closing fees: only
    as many shares as the account still holds on that side. ``marks``: {symbol: [shares left to give
    out (signed), price]}, used up by each algo in turn."""
    held, net = set(), 0.0
    for lot in still_open:
        mark = marks.get(lot["symbol"])
        sign = 1 if lot["side"] == "long" else -1
        if mark is None or mark[0] * sign <= 0:
            continue
        shares = min(float(lot["shares"]), abs(mark[0]))
        mark[0] -= sign * shares
        net += (mark[1] - lot["entry_price"]) * shares * sign
        held.add(lot["symbol"])
    return len(held), round(net, 2)


def calendar(folder: str, live: dict | None = None) -> list[dict]:
    """Each saved day's closed trades, all algos and per algo (those that closed any, the best first),
    with the day as TWS shows it where that was kept: the same totals as `build`'s for the day.

    ``live`` adds today as it stands, without saving it: {"day", "fills" (/orders/executions),
    "positions" (/positions/ rows), "account" (`account_today`, or None)}. Its algos also carry
    what they still hold (``open`` symbols, ``open_net``, from all their lots, older ones too)."""
    days = saved_days(folder, "9999-12-31")
    fills = live["fills"] if live else []
    today = live["day"] if live else None
    if not days and not fills:
        return []
    upto = max(filter(None, [today, *days[-1:]]))
    have, _, _, gaps, _, trades = _trades(folder, upto, fills)
    marks = {
        p["symbol"]: [float(p["position"]), float(p["marketPrice"])]
        for p in (live["positions"] if live else [])
        if p.get("secType", "STK") == "STK" and p.get("marketPrice") is not None
    }
    by_day: dict[str, list[dict]] = {d: [] for d in have}
    held = {a: open_results(lots, marks) for a, (_, lots) in trades.items()} if live else {}
    if live and (today in by_day or any(n for n, _ in held.values())):
        by_day.setdefault(today, [])
    for algo, (closed, _) in trades.items():
        for d, rows in by_day.items():
            t = [x for x in closed if ny_day(x["exit_time"]) == d]
            open_now, open_net = held.get(algo, (0, 0.0)) if d == today else (0, 0.0)
            if t or open_now:
                net, fees = sum(x["pnl"] for x in t), sum(x["fees"] for x in t)
                row = {"algo": algo, "trades": len(t), "net": round(net, 2), "fees": round(fees, 2)}
                if d == today:
                    row |= {"open": open_now, "open_net": open_net}
                rows.append(row)
    out = []
    for d, rows in sorted(by_day.items()):
        day = {
            "day": d,
            "trades": sum(r["trades"] for r in rows),
            "net": round(sum(r["net"] for r in rows), 2),
            "fees": round(sum(r["fees"] for r in rows), 2),
            "algos": sorted(rows, key=lambda r: r["net"] + r.get("open_net", 0.0), reverse=True),
            "account": load_account(folder, d),
            "incomplete": d in gaps,  # saved before its after-hours close: later fills are lost
        }
        if d == today:
            day |= {
                "live": True,
                "open": sum(r["open"] for r in rows),
                "open_net": round(sum(r["open_net"] for r in rows), 2),
                "account": max(  # the newer of the live figure and the one saved with the fills
                    filter(None, [live["account"], day["account"]]),
                    key=lambda a: a.get("at", ""),
                    default=None,
                ),
                "incomplete": False,
            }
        out.append(day)
    return out


def build(folder: str, day: str, live: list[dict] | None = None) -> list[dict]:
    """Per algo: the day's closed trades, all closed trades so far, what it
    still holds, and the checks against its expectation. ``live``: today's
    fills straight from the backend, merged by execId with the saved ones
    without saving them (the Discord notifier's hourly highlight)."""
    days, fills, left_out, gaps, dropped, trades = _trades(folder, day, live)
    out = []
    for algo, (closed, still_open) in trades.items():
        today = [t for t in closed if ny_day(t["exit_time"]) == day]
        by_hand = [t for t in closed if t["by_hand"]]
        net = sum(t["pnl"] for t in closed)
        exp = EXPECTATIONS.get(algo)
        # An algo is judged on its current version only (app/core/algo_versions.py), and from the
        # expectation's first day on: a re-set expectation can start later than the version.
        version, version_since, version_what = algo_versions.current(algo)
        current = [t for t in closed if ny_day(t["entry_time"]) >= version_since]
        since = max(version_since, exp.since if exp else "")
        judged = [t for t in closed if ny_day(t["entry_time"]) >= since]
        totals = {
            "days": len([d for d in days if d >= since]),
            "real_trades": len(judged),
            "real_pnl": sum(t["pnl"] for t in judged),
            "real_pnl_fixed": sum(t.get("pnl_fixed", t["pnl"]) for t in judged),
            "sim_trades": None,  # no simulated side here: see `backtest reconcile`
        }
        missing = sum(
            1
            for e in fills
            if e.get("orderRef") == PREFIX + algo
            and e.get("secType") != "BAG"  # a combo's summary row: its commissions are on the legs
            and e.get("commission") is None
            and ny_day(e["time"]) == day
        )
        out.append(
            {
                "algo": algo,
                "trades": len(today),
                "net": round(sum(t["pnl"] for t in today), 2),
                "fees": round(sum(t["fees"] for t in today), 2),
                "all_trades": len(closed),
                "all_net": round(net, 2),
                "all_fees": round(sum(t["fees"] for t in closed), 2),
                "all_net_fixed": round(sum(t.get("pnl_fixed", t["pnl"]) for t in closed), 2),
                # at IBKR Pro Tiered from each fill's liquidity: the live plan, whatever paper billed
                "net_tiered": round(sum(t.get("pnl_tiered", t["pnl"]) for t in today), 2),
                "all_net_tiered": round(sum(t.get("pnl_tiered", t["pnl"]) for t in closed), 2),
                "version": version,
                "version_since": version_since,
                "version_what": version_what,
                "version_trades": len(current),
                "version_net": round(sum(t["pnl"] for t in current), 2),
                "version_fees": round(sum(t["fees"] for t in current), 2),
                "version_net_fixed": round(sum(t.get("pnl_fixed", t["pnl"]) for t in current), 2),
                "version_net_tiered": round(sum(t.get("pnl_tiered", t["pnl"]) for t in current), 2),
                "by_hand": len(by_hand),
                "by_hand_net": round(sum(t["pnl"] for t in by_hand), 2),
                "open": still_open,
                "no_commission": missing,
                "excluded": sum(1 for e in left_out if e.get("orderRef") == PREFIX + algo),
                # Lots open when an incomplete day's save stopped (their close is lost).
                "dropped": [lot for lot in dropped if lot["orderRef"] == PREFIX + algo],
                "incomplete_days": gaps,
                "checks": check(totals, today, exp) if exp else [],
            }
        )
    return out


def format_report(day: str, rows: list[dict], days: int, account: dict | None = None) -> str:
    lines = [
        f"paper scorecard {day} (net of commissions, USD; {days} saved day(s))",
        f"  {'algo':<22}{'trades':>7}{'net':>9}{'fees':>8}{'open':>6}  | so far",
    ]
    for r in rows:
        if not (r["all_trades"] or r["open"]):
            continue  # never traded, or test fills only: the page leaves these out too
        lines.append(
            f"  {r['algo']:<22}{r['trades']:>7}{r['net']:>+9.2f}{r['fees']:>8.2f}"
            f"{len(r['open']):>6}  | v{r['version']}: {r['version_trades']} trades {r['version_net']:+.2f}"
            + (
                f" (older versions: {r['all_trades'] - r['version_trades']} trades "
                f"{r['all_net'] - r['version_net']:+.2f})"
                if r["all_trades"] > r["version_trades"]
                else ""
            )
            + (f" ({r['by_hand']} closed by hand {r['by_hand_net']:+.2f})" if r["by_hand"] else "")
            + (f" ({r['excluded']} test fill(s) left out)" if r.get("excluded") else "")
        )
    lines.append(
        f"  {'total':<22}{sum(r['trades'] for r in rows):>7}"
        f"{sum(r['net'] for r in rows):>+9.2f}{sum(r['fees'] for r in rows):>8.2f}"
    )
    if account:
        later = f", before {account['later']} later fill(s)" if account["later"] else ""
        lines.append(f"  TWS at {account['at'][11:16]}{later}: {account_line(account)}")
    waiting = sum(status == "WAIT" for r in rows for status, _ in r["checks"])
    gaps = rows[0]["incomplete_days"] if rows else []
    if gaps:
        lines.append(
            f"  NOTE    saved before the after-hours close (later fills lost): {', '.join(gaps)}"
        )
    for r in rows:
        for lot in r["dropped"]:
            lines.append(
                f"  NOTE    {r['algo']}: dropped {lot['symbol']} {lot['shares']:+g} opened "
                f"{lot['day']} (its close is in the lost fills)"
            )
    for r in rows:
        for status, line in r["checks"]:
            if status == "OUTSIDE":
                lines.append(f"  {status:<8}{r['algo']}: {line}")
        if r["no_commission"]:
            lines.append(
                f"  NOTE    {r['algo']}: {r['no_commission']} fill(s) without a commission yet; "
                "run again"
            )
    if waiting:
        lines.append(f"  {waiting} check(s) wait for more trades or days")
    return "\n".join(lines)


def today_ny() -> str:
    return str(datetime.now(NY).date())
