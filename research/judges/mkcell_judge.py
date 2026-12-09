"""H-MKCELL (REGISTRY R45, pre-registered 2026-12-07 08:5x ET, before the 12-07 open; no judge day exists yet).

Question (12-06 external review item 1 + the 12-07 brief): is there a cell of top trade rate's entries, defined by what
is known AT ENTRY, whose real trades net positive after fees, so that trading only that cell beats the shipped algo?

Data: the real round trips in algo/logs/top_trade_rate_journal.csv (real fills + commissions, as billed: Fixed on paper;
`net_pnl`). Every journal row counts (stop / trail / time / eod / flip / closed_while_stopped).
Cells (20, fixed here before any outcome was read; edges from the tune days' FEATURE terciles only):
  side: long | short
  spread (spread_pct, % of mid at entry): < 0.025 | 0.025-0.05 | >= 0.05
  vol (vol30_pct): < 0.8 | 0.8-1.7 | >= 1.7
  price (entry_price): < 70 | 70-115 | >= 115
  time (entry, New York): 09:30-10:30 | 10:30-14:00 | 14:00-16:00
  side x spread (6)
TUNE = the 8 journal days 2026-11-24..12-04 (already seen in other studies: variants on them are many, so tune only picks).
Pick: among cells with tune n >= 30, mean net > 0 and t >= 1.5, the (at most) 2 with the highest t. None -> FAIL at tune
(the brief's kill rule: no cell clears its costs), the judge never runs.
JUDGE = the first 8 RTH days from 2026-12-07 with ttr journal trades (outage spans are skipped by construction: no trade is
entered while IB is down; the day stays), run ONCE after the 8th day's after-close; until then --judge prints NOT READY.
PASS for a picked cell (t bar 2.0 for one pick, 2.3 for two): judge n >= 30, mean net > 0, t > bar, mean > 0 without the
single best trade, AND the skipped trades (outside the cell) sum < 0 on the judge days AND on the tune days (relative bar
vs shipped: keeping only the cell must beat trading everything in both parts). PASS -> PR: ttr enters only in that cell.
n < 30 on the 8 judge days -> NO VERDICT, extend to 12 judge days once; still < 30 -> FAIL.
Usage (from anywhere): mkcell_judge.py --tune | --judge [--days D1,..]   (--days only with --judge; default = the rule's)
"""

import csv
import math
import os
import statistics as st
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
JOURNAL = os.path.join(ROOT, "backend", "algo", "logs", "top_trade_rate_journal.csv")
NY = ZoneInfo("America/New_York")
TUNE = ["2026-11-24", "2026-11-25", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
JUDGE_FROM, JUDGE_DAYS, JUDGE_MAX, MIN_N = "2026-12-07", 8, 12, 30


def bucket(x, edges, names):
    for e, n in zip(edges, names, strict=False):
        if x < e:
            return n
    return names[-1]


def features(r):
    t = datetime.fromisoformat(r["entry_time"]) if "T" in r["entry_time"] or "-" in r["entry_time"] else None
    if t is None:
        t = datetime.fromisoformat(f"{r['date']} {r['entry_time']}")
    if t.tzinfo is not None:
        t = t.astimezone(NY)
    hm = t.hour * 60 + t.minute
    f = {"side": r["side"]}
    if r.get("spread_pct"):
        f["spread"] = bucket(float(r["spread_pct"]), [0.025, 0.05], ["sp<2.5bp", "sp2.5-5bp", "sp>=5bp"])
        f["side x spread"] = f"{r['side']} {f['spread']}"
    if r.get("vol30_pct"):
        f["vol"] = bucket(float(r["vol30_pct"]), [0.8, 1.7], ["vol<0.8", "vol0.8-1.7", "vol>=1.7"])
    f["price"] = bucket(float(r["entry_price"]), [70, 115], ["px<70", "px70-115", "px>=115"])
    f["time"] = bucket(hm, [630, 840], ["09:30-10:30", "10:30-14:00", "14:00-16:00"])
    return f


def trades(days):
    out = []
    with open(JOURNAL, newline="") as fh:
        journal = list(csv.DictReader(fh))
    for r in journal:
        if r["date"] in days and r.get("net_pnl") not in (None, ""):
            out.append((r, features(r), float(r["net_pnl"])))
    return out


def stats(xs):
    if len(xs) < 2:
        return len(xs), (xs[0] if xs else 0.0), None
    m, sd = st.mean(xs), st.stdev(xs)
    return len(xs), m, (m / (sd / math.sqrt(len(xs))) if sd else None)


def cells(rows):
    out = {}
    for _, f, net in rows:
        for k, v in f.items():
            out.setdefault((k, v), []).append(net)
    return out


def judge_days():
    with open(JOURNAL, newline="") as fh:
        days = sorted({r["date"] for r in csv.DictReader(fh) if r["date"] >= JUDGE_FROM})
    return days


def pick(tune_rows):
    rows = []
    for key, xs in sorted(cells(tune_rows).items()):
        n, m, t = stats(xs)
        rows.append((key, n, m, t))
    ok = [x for x in rows if x[1] >= MIN_N and x[2] > 0 and x[3] is not None and x[3] >= 1.5]
    return rows, sorted(ok, key=lambda x: -x[3])[:2]


def main():
    tune_rows = trades(set(TUNE))
    table, picks = pick(tune_rows)
    print(f"TUNE {TUNE[0]}..{TUNE[-1]}: {len(tune_rows)} trades, total net {sum(x[2] for x in tune_rows):+.2f}")
    for (k, v), n, m, t in table:
        print(f"  {k:14} {v:22} n {n:4} mean {m:+7.2f} t {(f'{t:+.2f}') if t is not None else '  -  '}")
    if not picks:
        print("H-MKCELL RESULT: FAIL at tune (no cell with n >= 30, mean > 0, t >= 1.5): judge not run")
        return
    print("PICK:", "; ".join(f"{k}={v} (n {n}, mean {m:+.2f}, t {t:+.2f})" for (k, v), n, m, t in picks))
    if "--judge" not in sys.argv:
        print("(tune only: no verdict)")
        return
    if "--days" in sys.argv:
        days = sys.argv[sys.argv.index("--days") + 1].split(",")
    else:
        days = judge_days()[:JUDGE_DAYS]
    if len(days) < JUDGE_DAYS:
        print(f"NOT READY: {len(days)} of {JUDGE_DAYS} judge days in the journal ({','.join(days)})")
        return
    jrows = trades(set(days))
    bar = 2.0 if len(picks) == 1 else 2.3
    print(f"JUDGE {days[0]}..{days[-1]} ({len(days)} days): {len(jrows)} trades, total net {sum(x[2] for x in jrows):+.2f}")
    any_pass = False
    for (k, v), *_ in picks:
        inside = [net for _, f, net in jrows if f.get(k) == v]
        skipped_j = sum(net for _, f, net in jrows if f.get(k) != v)
        skipped_t = sum(net for _, f, net in tune_rows if f.get(k) != v)
        n, m, t = stats(inside)
        if n < MIN_N:
            print(f"  {k}={v}: n {n} < {MIN_N}: NO VERDICT (extend to {JUDGE_MAX} judge days once; then FAIL)")
            continue
        ex_best = (sum(inside) - max(inside)) / (n - 1)
        ok = m > 0 and t is not None and t > bar and ex_best > 0 and skipped_j < 0 and skipped_t < 0
        any_pass |= ok
        print(f"  {k}={v}: n {n} mean {m:+.2f} t {t if t is None else round(t, 2)} (bar {bar}) ex-best {ex_best:+.2f} "
              f"skipped judge {skipped_j:+.2f} tune {skipped_t:+.2f} -> {'PASS' if ok else 'FAIL'}")  # fmt: skip
    print("H-MKCELL RESULT:", "PASS: PR to keep only the passing cell" if any_pass else "FAIL")


if __name__ == "__main__":
    main()
