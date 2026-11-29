"""H-FADE judge (pre-registered 2026-11-28, run ONCE on fresh days): sell into a depth-weighted bid-heavy book / buy into
an ask-heavy one (the ttr signal inverted), cross the spread in, cross out after H = 30 s, $1 / order at $20k (1 bp round trip).
Usage (from the repo root):  .venv/bin/python research/judges/ fade_judge.py 2026-11-30,2026-12-01,...   (days with book / book_ttr recordings)
Dry run on the 11-23..27 days is exploratory only."""
import os, statistics as st, sys
from bisect import bisect_right
from collections import defaultdict
from datetime import date

import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
_sys.path.insert(0, _os.path.join(_ROOT, "backend"))  # backtest.*
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # the sibling judges
DATA = _os.path.join(_ROOT, "backend", "backtest", "data")
from backtest.book import read, recorded  # noqa: E402
from explore_signals import detect  # noqa: E402

DATA, FEE_BP = "backtest/data", 1.0
HS = (15, 30, 60)  # 30 is the decision, the others are reported


def main(days):
    seen = {}
    for root in ("book", "book_ttr"):
        for d, s in recorded(os.path.join(DATA, root)):
            if d in days:
                rows = read(d, s, os.path.join(DATA, root))
                if (d, s) not in seen or len(rows) > len(seen[(d, s)]):
                    seen[(d, s)] = rows
    res = {h: [] for h in HS}  # (day, symbol, net bp)
    for (d, sym), rows in seen.items():
        times = [r.ts for r in rows]
        for i, side in detect(rows, "fade"):
            r = rows[i]
            for h in HS:
                j = bisect_right(times, r.ts + h) - 1
                if j <= i or times[j] < r.ts + h - 6:
                    continue
                ex = rows[j]
                px = r.ask if side == 1 else r.bid
                net = side * (ex.mid - px) / r.mid * 1e4 - (ex.ask - ex.bid) / 2 / r.mid * 1e4 - FEE_BP
                res[h].append((d, sym, net))
    print(f"{len(seen)} symbol-days, days {sorted(days)}")
    for h in HS:
        rs = res[h]
        if not rs:
            print(h, "no signals"); continue
        byday = defaultdict(list)
        for d, _, x in rs:
            byday[d].append(x)
        bysym = defaultdict(float)
        for d, s_, x in rs:
            bysym[(d, s_)] += x
        top = max(bysym, key=bysym.get)
        rest = [x for d, s_, x in rs if (d, s_) != top]
        pos_days = sum(st.mean(v) > 0 for v in byday.values())
        print(f"H={h:3d}s n={len(rs):4d} net/signal {st.mean(x for *_, x in rs):+6.2f} bp | median {st.median(x for *_, x in rs):+5.1f} | "
              f"days positive {pos_days}/{len(byday)} | without best symbol-day {st.mean(rest) if rest else float('nan'):+6.2f}")
        print("   " + ", ".join(f"{d.strftime('%m-%d')} {st.mean(v):+.1f} (n{len(v)})" for d, v in sorted(byday.items())))


main({date.fromisoformat(x) for x in (sys.argv[1].split(",") if len(sys.argv) > 1 else ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27"])})
