"""H-CMAKER judge (pre-registered 2026-11-28; the primary is T=10 H=30, others reported): contrarian maker at the touch (Albers et al. 2025, 'Reversals'): on the ttr signal's inverted side rest at our own
touch (to sell a bid-heavy book we post at the ask), filled when the touch moves through; cross out after H. Net of the exit
half-spread and 1 bp fees. Usage (from the repo root):  .venv/bin/python research/judges/ cmaker_judge.py DAY,DAY,...  (default: the 11-23..27 days = exploratory only)"""
import os, statistics as st, sys
from datetime import date
from bisect import bisect_right
from collections import defaultdict

import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
_sys.path.insert(0, _os.path.join(_ROOT, "backend"))  # backtest.*
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # the sibling judges
DATA = _os.path.join(_ROOT, "backend", "backtest", "data")
from backtest.book import read, recorded  # noqa: E402
from explore_signals import detect  # noqa: E402

DATA, FEE_BP = "backtest/data", 1.0
DAYS = {date.fromisoformat(x) for x in sys.argv[1].split(',')} if len(sys.argv) > 1 else None
seen = {}
for root in ("book", "book_ttr"):
    for d, s in recorded(os.path.join(DATA, root)):
        if DAYS and d not in DAYS:
            continue
        rows = read(d, s, os.path.join(DATA, root))
        if (d, s) not in seen or len(rows) > len(seen[(d, s)]):
            seen[(d, s)] = rows
for T in (10, 30):
    for H in (30, 60):
        res, byday, nsig = [], defaultdict(list), 0
        for (d, sym), rows in seen.items():
            times = [r.ts for r in rows]
            for i, side in detect(rows, "fade"):
                nsig += 1
                r = rows[i]
                px = r.bid if side == 1 else r.ask  # rest at our own touch
                j = i + 1
                while j < len(rows) and rows[j].ts <= r.ts + T:
                    q = rows[j]
                    if (side == 1 and q.bid < px) or (side == -1 and q.ask > px):
                        k = bisect_right(times, q.ts + H) - 1
                        if k > j and times[k] >= q.ts + H - 6:
                            ex = rows[k]
                            net = side * (ex.mid - px) / r.mid * 1e4 - (ex.ask - ex.bid) / 2 / r.mid * 1e4 - FEE_BP
                            res.append((d, sym, net)); byday[d].append(net)
                        break
                    j += 1
        per_sig = sum(x for *_, x in res) / nsig
        if not res:
            print(T, H, "no fills"); continue
        print(f"T={T:2d} H={H:3d} signals {nsig} filled {len(res)} ({len(res)/nsig:.0%}) net/filled {st.mean(x for *_, x in res):+6.2f} "
              f"median {st.median(x for *_, x in res):+5.1f} net/signal {per_sig:+6.2f} | "
              + ", ".join(f"{d.strftime('%m-%d')} {st.mean(v):+.1f}(n{len(v)})" for d, v in sorted(byday.items())))
