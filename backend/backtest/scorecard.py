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

Test fills are left out: an end-to-end test of an algo's order path on paper
trades under that algo's tag, but isn't one of its trades. ``excluded.json`` in
the same folder lists them as ``[{"execId": ..., "reason": ...}]``; each algo's
row reports how many of its fills were left out.
"""

import json
import os
import re
from datetime import datetime

from app.core.market_calendar import NY

from . import DATA_DIR
from .reconcile import EXPECTATIONS, _when, check, round_trips

EXECUTIONS_DIR = os.path.join(DATA_DIR, "executions")
PREFIX = "algo:"
EXCLUDED = "excluded.json"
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


def save(folder: str, executions: list[dict]) -> dict[str, int]:
    """Merge executions into their day's file; returns {day: fills in file}.
    A row already saved is replaced only by one that knows its commission
    (IB reports commissions a moment after the fill)."""
    by_day: dict[str, list[dict]] = {}
    for e in executions:
        by_day.setdefault(ny_day(e["time"]), []).append(e)
    out = {}
    for day, rows in by_day.items():
        kept = {e["execId"]: e for e in load(folder, day)}
        for e in rows:
            old = kept.get(e["execId"])
            if old is None or old.get("commission") is None or e.get("commission") is not None:
                kept[e["execId"]] = e
        rows = sorted(kept.values(), key=lambda e: (_when(e["time"]), e["execId"]))
        os.makedirs(folder, exist_ok=True)
        tmp = _path(folder, day) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(rows, f, indent=1)
        os.replace(tmp, _path(folder, day))
        out[day] = len(rows)
    return out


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


def build(folder: str, day: str) -> list[dict]:
    """Per algo: the day's closed trades, all closed trades so far, what it
    still holds, and the checks against its expectation."""
    days = saved_days(folder, day)
    excluded = load_excluded(folder)
    fills, left_out = [], []
    for d in days:
        for e in load(folder, d):
            # permId is unique for good; an orderId can come back after a restart.
            e = {**e, "orderId": e.get("permId") or e.get("orderId")}
            (left_out if str(e.get("execId")) in excluded else fills).append(e)
    fills = attribute_hand_closes(fills)
    refs = {e.get("orderRef") or "" for e in fills + left_out}
    algos = sorted({r[len(PREFIX) :] for r in refs if r.startswith(PREFIX)} | set(EXPECTATIONS))
    out = []
    for algo in algos:
        closed, still_open = round_trips(fills, PREFIX + algo)
        today = [t for t in closed if ny_day(t["exit_time"]) == day]
        by_hand = [t for t in closed if t["by_hand"]]
        net = sum(t["pnl"] for t in closed)
        totals = {
            "days": len(days),
            "real_trades": len(closed),
            "real_pnl": net,
            "sim_trades": None,  # no simulated side here: see `backtest reconcile`
        }
        exp = EXPECTATIONS.get(algo)
        missing = sum(
            1
            for e in fills
            if e.get("orderRef") == PREFIX + algo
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
                "by_hand": len(by_hand),
                "by_hand_net": round(sum(t["pnl"] for t in by_hand), 2),
                "open": still_open,
                "no_commission": missing,
                "excluded": sum(1 for e in left_out if e.get("orderRef") == PREFIX + algo),
                "checks": check(totals, today, exp) if exp else [],
            }
        )
    return out


def format_report(day: str, rows: list[dict], days: int) -> str:
    lines = [
        f"paper scorecard {day} (net of commissions, USD; {days} saved day(s))",
        f"  {'algo':<22}{'trades':>7}{'net':>9}{'fees':>8}{'open':>6}  | so far",
    ]
    for r in rows:
        lines.append(
            f"  {r['algo']:<22}{r['trades']:>7}{r['net']:>+9.2f}{r['fees']:>8.2f}"
            f"{len(r['open']):>6}  | {r['all_trades']} trades {r['all_net']:+.2f}"
            + (f" ({r['by_hand']} closed by hand {r['by_hand_net']:+.2f})" if r["by_hand"] else "")
            + (f" ({r['excluded']} test fill(s) left out)" if r.get("excluded") else "")
        )
    lines.append(
        f"  {'total':<22}{sum(r['trades'] for r in rows):>7}"
        f"{sum(r['net'] for r in rows):>+9.2f}{sum(r['fees'] for r in rows):>8.2f}"
    )
    waiting = sum(status == "WAIT" for r in rows for status, _ in r["checks"])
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
