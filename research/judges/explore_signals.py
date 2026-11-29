"""EXPLORATORY (not a test; the variants are counted in the log): which book-signal definitions move the mid in
their direction, before any cost? Gross signed mid move (bp) at 5 / 15 / 30 / 60 s per signal type.
Imported by book judges (`detect`). Usage (any folder): explore_signals.py [--data DIR]"""
import os
import os as _os
import statistics as st
import sys as _sys
from bisect import bisect_right
from collections import defaultdict

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
_sys.path.insert(0, _os.path.join(_ROOT, "backend"))  # backtest.*
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # the sibling judges
DATA = _os.path.join(_ROOT, "backend", "backtest", "data")
from backtest.book import read, recorded  # noqa: E402

HS = (5, 15, 30, 60)
W, REFRACT, MAX_GAP = 5, 60.0, 3.0


def l1(r):
    if not r.bids or not r.asks:
        return None
    b, a = r.bids[0][1], r.asks[0][1]
    return (b - a) / (b + a) if b + a else None


def streams(rows):
    """per row: (depth imbalance, level-1 imbalance)"""
    return [(r.imbalance, l1(r)) for r in rows]


def detect(rows, kind):
    s = streams(rows)
    out, last_sig = [], float("-inf")
    for i in range(W, len(rows)):
        r = rows[i]
        if r.ts - last_sig < REFRACT:
            continue
        win = rows[i - W + 1 : i + 1]
        if win[-1].ts - win[0].ts > W * MAX_GAP:
            continue
        d = [s[k][0] for k in range(i - W + 1, i + 1)]
        o = [s[k][1] for k in range(i - W + 1, i + 1)]
        if any(x is None for x in d) or any(x is None for x in o):
            continue
        md, mo = sum(d) / W, sum(o) / W
        side = 0
        if kind in ("base", "fade"):
            side = 1 if (md >= 0.6 and d[-1] >= 0.45) else -1 if (md <= -0.6 and d[-1] <= -0.45) else 0
            if kind == "fade":
                side = -side
        elif kind == "L1":
            side = 1 if (mo >= 0.6 and o[-1] >= 0.45) else -1 if (mo <= -0.6 and o[-1] <= -0.45) else 0
        elif kind == "delta":  # a fresh swing in the depth imbalance, not a standing lean
            prev = s[i - W][0]
            if prev is not None:
                side = 1 if (d[-1] - prev >= 0.8 and d[-1] >= 0.3) else -1 if (d[-1] - prev <= -0.8 and d[-1] <= -0.3) else 0
        elif kind == "agree":  # depth and level-1 both lean the same way
            side = 1 if (md >= 0.6 and mo >= 0.6) else -1 if (md <= -0.6 and mo <= -0.6) else 0
        if side:
            last_sig = r.ts
            out.append((i, side))
    return out


def main(argv=None):
    argv = _sys.argv[1:] if argv is None else argv
    data = argv[argv.index("--data") + 1] if "--data" in argv else DATA
    seen = {}
    for root in ("book", "book_ttr"):
        for d, s in recorded(os.path.join(data, root)):
            rows = read(d, s, os.path.join(data, root))
            if (d, s) not in seen or len(rows) > len(seen[(d, s)]):
                seen[(d, s)] = rows
    if not seen:  # an empty read must not pass for "no signals"
        _sys.exit(f"no book recordings under {data}")
    print(f"{len(seen)} symbol-days")
    for kind in ("base", "fade", "L1", "delta", "agree"):
        acc = {h: [] for h in HS}
        hs = []
        byday = defaultdict(lambda: {h: [] for h in HS})
        for (d, _sym), rows in seen.items():
            times = [r.ts for r in rows]
            for i, side in detect(rows, kind):
                r = rows[i]
                hs.append((r.ask - r.bid) / 2 / r.mid * 1e4)
                for h in HS:
                    j = bisect_right(times, r.ts + h) - 1
                    if j > i and times[j] >= r.ts + h - 6:
                        mv = side * (rows[j].mid - r.mid) / r.mid * 1e4
                        acc[h].append(mv)
                        byday[d][h].append(mv)
        n = len(hs)
        if not n:
            print(kind, "no signals"); continue
        line = " | ".join(f"{h}s mean {st.mean(acc[h]):+6.1f} med {st.median(acc[h]):+5.1f} pos {sum(x > 0 for x in acc[h]) / len(acc[h]):.0%}" for h in HS if acc[h])
        print(f"{kind:6s} n={n:4d} half-spread med {st.median(hs):4.1f} bp | {line}")
        print("       by day (30 s mean): " + ", ".join(f"{d.strftime('%m-%d')} {st.mean(v[30]):+.1f} (n{len(v[30])})" for d, v in sorted(byday.items()) if v[30]))


if __name__ == "__main__":
    main()
