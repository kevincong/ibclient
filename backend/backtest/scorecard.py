"""One paper day, every algo: its real round trips after commissions against
the expectation written down before its paper run.

``python -m backtest scorecard`` (after the close, or any time) first saves the
backend's ``/orders/executions`` in ``backtest/data/executions/<day>.json``,
merged by ``execId``, because IB keeps today's fills only. Round trips are then
built from every saved day, so a position opened on one day and closed on
another is one trade on the day it closed, not a fresh short. Days are New York
dates: an overnight fill at 21:00 belongs to that evening.

Fills carry the algo's ``orderRef``; a position an algo opened but a person
closed (dashboard, Claude app) stays "open" here.
"""

import json
import os
from datetime import datetime

from app.core.market_calendar import NY

from . import DATA_DIR
from .reconcile import EXPECTATIONS, _when, check, round_trips

EXECUTIONS_DIR = os.path.join(DATA_DIR, "executions")
PREFIX = "algo:"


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
    return sorted(f[:-5] for f in os.listdir(folder) if f.endswith(".json") and f[:-5] <= upto)


def build(folder: str, day: str) -> list[dict]:
    """Per algo: the day's closed trades, all closed trades so far, what it
    still holds, and the checks against its expectation."""
    days = saved_days(folder, day)
    fills = []
    for d in days:
        # permId is unique for good; an orderId can come back after a restart.
        fills += [{**e, "orderId": e.get("permId") or e.get("orderId")} for e in load(folder, d)]
    refs = {e.get("orderRef") or "" for e in fills}
    algos = sorted({r[len(PREFIX) :] for r in refs if r.startswith(PREFIX)} | set(EXPECTATIONS))
    out = []
    for algo in algos:
        closed, still_open = round_trips(fills, PREFIX + algo)
        today = [t for t in closed if ny_day(t["exit_time"]) == day]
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
                "open": still_open,
                "no_commission": missing,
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
