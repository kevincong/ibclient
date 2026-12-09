"""H-COST: round-trip cost (bp of notional) by symbol and order size, RTH, from recorded 5-s quotes.
Cost = 2 x commission (IBKR Pro fixed: $0.005/sh, min $1, max 1% of value) + 1 half-spread entry-and-exit crossing (taker both ways = full spread).
Reports taker (cross both) and maker-entry (cross exit only) round trips; min edge to break even."""
import glob
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "backend"))
from backtest import columnar

Q = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "backend", "backtest", "data", "quotes")
def rth(ny): h, m = int(ny[11:13]), int(ny[14:16]); return 570 <= h*60+m < 960
def comm(sh, px): return min(max(0.005*sh, 1.0), 0.01*sh*px)
rows = {}
for f in sorted(os.path.join(d, n) for d in glob.glob(f"{Q}/*/") for n in columnar.names(d, recording=True)):
    sym = os.path.basename(f)[:-4]
    for r in columnar.dict_rows(f, recording=True):
        try:
            b, a = float(r["bid"]), float(r["ask"])
        except ValueError:
            continue
        if r["live"] != "True" or a <= b or not rth(r["ny"]):
            continue
        rows.setdefault(sym, []).append((b, a))
print("sym  n  px  spread_bp(med)  | round-trip bp taker / maker-entry at $5k $20k $100k $200k $500k")
for sym, v in sorted(rows.items()):
    px = statistics.median((b+a)/2 for b, a in v); sp = statistics.median((a-b)/((a+b)/2)*1e4 for b, a in v)
    out = []
    for N in (5e3, 2e4, 1e5, 2e5, 5e5):
        sh = max(1, round(N/px)); fee = 2*comm(sh, px)/(sh*px)*1e4
        out.append(f"{fee+sp:5.2f}/{fee+sp/2:5.2f}")
    print(f"{sym:5s}{len(v):6d} {px:7.1f} {sp:6.2f}  | " + "  ".join(out))
