"""Scorecard vs the algos' own logged exit P&L for one day (scripts/after_close.sh step 7).

Usage: python scripts/pnl_check.py DAY SCORECARD_JSON LOG_DIR

Two independent records of the same number: the scorecard (built from IB's
fills by algo tag) and each algo's own exit lines (``pnl=`` / ``realized=``).
CHECK = the logged exits differ from both the scorecard's net and its gross by
more than $5 + half the day's fees: mis-paired fills or a mis-booked exit. Its
first run found top_trade_rate booking another algo's fills (2026-11-27, #156).
"""

import glob
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

PNL = re.compile(r"(?:\bpnl=|realized=)([+-]?\d+(?:\.\d+)?)")
STAMP = re.compile(r"^\[(?:(\d\d)-(\d\d) )?(\d\d):(\d\d):(\d\d)\]")
RUN_FILE = re.compile(r"_(\d{8})_\d{6}\.log$")
# An exit line's verb: dual momentum's rotation sell says "rotated out" (12-10: its realized -53.34 went uncounted).
EXIT_WORDS = ("exited", "closed", "rotated out")
NY = ZoneInfo("America/New_York")


def day_lines(key: str, day: str, logs: str) -> list[str]:
    """``key``'s run-log lines dated ``day``, across its run logs, in file order.

    Lines stamped ``[MM-DD HH:MM:SS]`` carry their date; ``[HH:MM:SS]`` lines
    take the run file's start date, plus one day each time the clock wraps. A
    wrap only says a midnight passed, not how many: an algo silent over a weekend
    wraps once from Friday to Monday. So the lines after the last wrap take the
    file's last-write date (New York) when that is later: the day a run is
    checked is the day its log was last written (2026-11-30: gap continuation's
    and ORB's Monday exits read as Saturday's and were flagged).
    """
    out = []
    target = date.fromisoformat(day)
    for path in sorted(glob.glob(os.path.join(logs, f"{key}_2*.log"))):
        m = RUN_FILE.search(path)
        if not m:
            continue
        d = start = date(int(m[1][:4]), int(m[1][4:6]), int(m[1][6:]))
        if d > target:
            continue
        written = datetime.fromtimestamp(os.path.getmtime(path), NY).date()
        rows = []  # (date, wrap segment or None for dated lines, line)
        last, segment = None, 0
        with open(path, errors="replace") as f:
            for line in f:
                st = STAMP.match(line)
                if not st:
                    continue
                if st[
                    1
                ]:  # dated: its own month and day; a month before the file's start is next year
                    mo, dd = int(st[1]), int(st[2])
                    rows.append((date(d.year + (mo < start.month), mo, dd), None, line))
                    continue
                hms = st[3] + st[4] + st[5]
                if last is not None and hms < last:
                    d += timedelta(days=1)
                    segment += 1
                last = hms
                rows.append((d, segment, line))
        for current, seg, line in rows:
            if seg == segment and written > current:
                current = written  # the last stretch of time-only lines
            if current == target:
                out.append(line.rstrip("\n"))
    return out


def logged(key: str, day: str, logs: str) -> tuple[float, int]:
    """Sum and count of ``key``'s exit lines (``pnl=`` / ``realized=``) dated ``day``."""
    total, n = 0.0, 0
    for line in day_lines(key, day, logs):
        if not any(word in line for word in EXIT_WORDS):
            continue
        p = PNL.search(line)
        if p:
            total += float(p[1])
            n += 1
    return round(total, 2), n


def main() -> int:
    day, scorecard_path, logs = sys.argv[1], sys.argv[2], sys.argv[3]
    with open(scorecard_path) as f:
        rows = json.load(f)
    rows = rows["rows"] if isinstance(rows, dict) else rows
    flagged = 0
    print(
        f"scorecard vs logged exits, {day} (flag: gap to both net and gross > $5 + half the fees)"
    )
    for r in rows:
        total, n = logged(r["algo"], day, logs)
        if not n and not r["trades"]:
            continue
        net, gross = r["net"], round(r["net"] + r["fees"], 2)
        gap = min(abs(total - net), abs(total - gross))
        limit = 5 + 0.5 * r["fees"]
        flag = gap > limit
        flagged += flag
        print(
            f"  {'CHECK' if flag else 'ok   '} {r['algo']:<22} scorecard {r['trades']:>3} trades "
            f"net {net:+8.2f} gross {gross:+8.2f} | log {n:>3} exits {total:+8.2f} | "
            f"gap {gap:.2f} (limit {limit:.2f})"
        )
    print(f"{flagged} algo(s) to check" if flagged else "all consistent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
