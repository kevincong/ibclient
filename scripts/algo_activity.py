"""What each trading algo did on a day, and which ones went quiet (scripts/after_close.sh step 7e).

Usage: python scripts/algo_activity.py DAY LOG_DIR [--idle-days N]

Read-only: it reads the run logs (``algo/logs/<key>_<start>.log``), dates each line as
``pnl_check.day_lines`` does, and classifies it as the dashboard does (``algo_service.classify``:
order / fill / exit / risk / skip / error / info). Per trading algo of the registry it prints the
day's counts, the last fill and the most frequent skip and error lines (symbols and numbers
blanked, so "[QQQ] skip: width 5.00 > 300" and "[SPY] skip: width 2.50 > 300" count together).

IDLE = no fill on the day nor on the trading days before it, N days in a row by the algo's registry
horizon (``IDLE_DAYS``: 3 for scalp / intraday, 10 multi-day, 45 overnight, 20 multi-week, 65 multi-month; ``--idle-days``
overrides it for all), with the reasons it gave. An algo without a fill on the day also gets a line with its
most frequent skips, whatever its horizon, so a silent bug (option_regime skipped QQQ 11-27..30 on an unlisted
strike width, unnoticed for 4 days) shows up the first evening.
"""

import argparse
import glob
import os
import re
import sys
from collections import Counter
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "backend"))

from backtest.redact import mask  # noqa: E402
from pnl_check import day_lines  # noqa: E402

from app.core.market_calendar import is_trading_day  # noqa: E402
from app.services.algos.algo_service import ALGOS, parse_line  # noqa: E402

SYMBOL = re.compile(r"^\[[A-Z0-9./]+\]\s*")
NUMBER = re.compile(r"[+-]?\$?\d[\d,]*(?:\.\d+)?%?")
TOP = 3


def reason(text: str) -> str:
    """A line's text with its symbol prefix dropped and numbers blanked, cut to 80 characters."""
    t = NUMBER.sub("#", SYMBOL.sub("", text))
    return re.sub(r"\s+", " ", t).strip()[:80]


def activity(key: str, day: str, logs: str) -> dict:
    kinds: Counter = Counter()
    skips: Counter = Counter()
    errors: Counter = Counter()
    last_fill = None
    lines = day_lines(key, day, logs)
    for raw in lines:
        row = parse_line(raw)
        kinds[row["kind"]] += 1
        if row["kind"] == "skip":
            skips[reason(row["text"])] += 1
        elif row["kind"] == "error":
            errors[reason(row["text"])] += 1
        elif row["kind"] == "fill":
            last_fill = (row["time"] or "")[-8:]
    return {
        "lines": len(lines),
        "kinds": kinds,
        "skips": skips,
        "errors": errors,
        "last_fill": last_fill,
    }


def previous_trading_days(day: str, n: int) -> list[str]:
    out, d = [], date.fromisoformat(day)
    while len(out) < n:
        d -= timedelta(days=1)
        if is_trading_day(d):
            out.append(d.isoformat())
    return out


def first_log_day(key: str, logs: str) -> str:
    """The start date of the algo's oldest run log ("9999-12-31" if none)."""
    days = []
    for path in glob.glob(os.path.join(logs, f"{key}_2*.log")):
        m = re.search(r"_(\d{4})(\d{2})(\d{2})_\d{6}\.log$", path)
        if m:
            days.append(f"{m[1]}-{m[2]}-{m[3]}")
    return min(days, default="9999-12-31")


def top(counter: Counter) -> str:
    return "; ".join(f"'{r}' x{n}" for r, n in counter.most_common(TOP)) or "none"


# Trading days without a fill before an algo reads IDLE, by its registry horizon: an intraday algo
# quiet for 3 days is news, a monthly rotation quiet for 3 days is normal.
IDLE_DAYS = {
    "Scalp": 3,
    "Intraday": 3,
    "Overnight": 45,
    "Multi-day": 10,
    "Multi-week": 20,
    "Multi-month": 65,
}
DEFAULT_IDLE_DAYS = 3


def report(day: str, logs: str, idle_days: int | None = None) -> str:
    """``idle_days`` (in a row, the day included) overrides the per-horizon ``IDLE_DAYS``."""
    rule = (
        f"{idle_days} trading days"
        if idle_days
        else "3 / 10 / 20 / 45 / 65 trading days by horizon"
    )
    out = [f"algo activity {day} (run-log lines dated that day; IDLE = no fill in {rule})"]
    idle = []
    for a in ALGOS:
        if not a.get("trades", True) or not a.get("orders", True):  # tools and shadows
            continue
        key = a["key"]
        act = activity(key, day, logs)
        k = act["kinds"]
        if not act["lines"]:
            out.append(f"  {key:<22} no log lines")
        else:
            out.append(
                f"  {key:<22} lines {act['lines']:>5} orders {k['order']:>3} fills {k['fill']:>3} "
                f"exits {k['exit']:>3} skips {k['skip']:>4} errors {k['error']:>3} | last fill "
                f"{act['last_fill'] or '-'}"
            )
            if k["error"]:
                out.append(f"      errors: {top(act['errors'])}")
            if not k["fill"] and k["skip"]:  # what it waited for today, whatever its horizon
                out.append(f"      skips: {top(act['skips'])}")
        if k["fill"]:
            continue
        n = idle_days or IDLE_DAYS.get(a.get("horizon") or "", DEFAULT_IDLE_DAYS)
        window = previous_trading_days(day, n - 1)
        if window and first_log_day(key, logs) > window[-1]:
            continue  # too little history to call it idle yet
        before = [activity(key, d, logs) for d in window]
        if any(b["kinds"]["fill"] for b in before):
            continue
        skips = act["skips"] + sum((b["skips"] for b in before), Counter())
        quiet = sum(1 for b in [act, *before] if not b["lines"])
        idle.append(
            f"  IDLE {key} ({a.get('horizon') or '?'}): no fill in {n} trading days"
            + (f", {quiet} of them without a log line" if quiet else "")
            + f" | top skips: {top(skips)}"
        )
    return "\n".join(out + (idle or ["no idle algo"]))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("day")
    ap.add_argument("logs")
    ap.add_argument(
        "--idle-days", type=int, help="override the per-horizon IDLE_DAYS for every algo"
    )
    a = ap.parse_args()
    print(mask(report(a.day, a.logs, a.idle_days)))  # error lines can quote paths or ids
    return 0


if __name__ == "__main__":
    sys.exit(main())
