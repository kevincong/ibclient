"""H-PASS: after the ttr book signal, does posting at the touch beat crossing the spread?
Pre-registered in the research log (2026-11-28). Run from the repo root:  .venv/bin/python research/judges/pass_entry.py
Aggressive: long pays the ask, short the bid; passive: rests at own touch and is filled only when the
touch moves THROUGH it (bid < our price for a buy): the conservative proxy (a cleared level fills everyone in it).
Both are marked to the mid H seconds after the entry (so the exit's spread cost is the same in both and left out).
"""
import os, random, sys
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
_sys.path.insert(0, _os.path.join(_ROOT, "backend"))  # backtest.*
DATA = _os.path.join(_ROOT, "backend", "backtest", "data")
from backtest.book import read, recorded  # noqa: E402

if not _os.path.isdir(_os.path.join(DATA, "book")):
    _sys.exit(f"no book recordings in {DATA}: run this in the checkout that has backend/backtest/data")

ENTER, LAST_MIN, WINDOW, REFRACT, MAX_GAP = 0.6, 0.45, 5, 60.0, 3.0
H = 60.0
T_FILL = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0


def signals(rows):
    out, window, last_ts, last_sig = [], [], None, float("-inf")
    for i, r in enumerate(rows):
        if r.imbalance is None:
            continue
        if last_ts is None or r.ts - last_ts > MAX_GAP:
            window = []
        last_ts = r.ts
        window = [*window[-(WINDOW - 1):], r.imbalance]
        if len(window) < WINDOW or r.ts - last_sig < REFRACT:
            continue
        m = sum(window) / WINDOW
        side = 1 if (m >= ENTER and r.imbalance >= LAST_MIN) else -1 if (m <= -ENTER and r.imbalance <= -LAST_MIN) else 0
        if side:
            last_sig = r.ts
            out.append((i, side))
    return out


def mid_at(rows, times, t):
    j = bisect_right(times, t) - 1
    return rows[j].mid if j >= 0 and times[j] >= t - 6 else None


def one(rows):
    times = [r.ts for r in rows]
    res = []
    for i, side in signals(rows):
        r = rows[i]
        mid = r.mid
        px_agg = r.ask if side == 1 else r.bid
        m60 = mid_at(rows, times, r.ts + H)
        if m60 is None:
            continue
        agg = side * (m60 - px_agg) / mid * 1e4
        px_p = r.bid if side == 1 else r.ask
        fill_at = None
        j = i + 1
        while j < len(rows) and rows[j].ts <= r.ts + T_FILL:
            q = rows[j]
            if (side == 1 and q.bid < px_p) or (side == -1 and q.ask > px_p):
                fill_at = q.ts
                break
            j += 1
        pas = None
        if fill_at is not None:
            mf = mid_at(rows, times, fill_at + H)
            if mf is not None:
                pas = side * (mf - px_p) / mid * 1e4
        res.append(dict(agg=agg, pas=pas, spread=(r.ask - r.bid) / mid * 1e4, filled=fill_at is not None and pas is not None))
    return res


def main():
    seen = {}
    for root in ("book", "book_ttr"):
        for d, s in recorded(os.path.join(DATA, root)):
            rows = read(d, s, os.path.join(DATA, root))
            if (d, s) not in seen or len(rows) > len(seen[(d, s)]):
                seen[(d, s)] = rows
    cells = {k: one(v) for k, v in seen.items()}
    allr = [x for v in cells.values() for x in v]
    print(f"T_FILL={T_FILL}s H={H}s symbol-days={len(cells)} signals={len(allr)}")

    def summ(label, rs):
        if not rs:
            return print(label, "no signals")
        n = len(rs)
        agg = sum(x["agg"] for x in rs) / n
        f = [x for x in rs if x["filled"]]
        pas_sig = sum(x["pas"] for x in f) / n  # unfilled = 0
        pas_fill = sum(x["pas"] for x in f) / len(f) if f else float("nan")
        # the same signals' aggressive result among the ones that did fill (adverse selection)
        agg_f = sum(x["agg"] for x in f) / len(f) if f else float("nan")
        print(f"{label:28s} n={n:4d} fill={len(f)/n:5.1%} | agg/signal {agg:+7.2f} bp | passive/signal {pas_sig:+7.2f} bp"
              f" | passive/filled {pas_fill:+7.2f} | agg on the same filled {agg_f:+7.2f} | diff/signal {pas_sig-agg:+7.2f}")

    summ("ALL", allr)
    by_day = defaultdict(list)
    for (d, s), v in cells.items():
        by_day[d].extend(v)
    for d in sorted(by_day):
        summ(f"day {d}", by_day[d])
    for lo, hi in ((0, 3), (3, 8), (8, 20), (20, 1e9)):
        summ(f"spread {lo}-{hi if hi < 1e8 else 'inf'} bp", [x for x in allr if lo <= x["spread"] < hi])
    # bootstrap over symbol-days: difference per signal
    keys = list(cells)
    rng = random.Random(7)
    diffs = []
    for _ in range(1000):
        pick = [rng.choice(keys) for _ in keys]
        rs = [x for k in pick for x in cells[k]]
        if not rs:
            continue
        d_ = sum((x["pas"] if x["filled"] else 0.0) - x["agg"] for x in rs) / len(rs)
        diffs.append(d_)
    diffs.sort()
    print(f"bootstrap (symbol-days) passive - aggressive per signal: 5% {diffs[int(.05*len(diffs))]:+.2f}  median {diffs[len(diffs)//2]:+.2f}  95% {diffs[int(.95*len(diffs))]:+.2f} bp")


main()
