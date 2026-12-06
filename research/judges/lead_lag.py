"""H-LEAD: 5-s lead-lag between liquid names (rule in the research log, 2026-11-28 12:3x). Run from the repo root:
.venv/bin/python research/judges/lead_lag.py"""
import math
import os
import statistics as st
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "backend"))
from backtest import columnar

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "backend", "backtest", "data", "quotes")

if not os.path.isdir(ROOT):
    sys.exit(f"no quote recordings in {ROOT}: run this in the checkout that has backend/backtest/data")
DAYS = ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27"]
PAIRS = [("SPY", "QQQ"), ("QQQ", "SPY"), ("NVDA", "QQQ"), ("NVDA", "SOXL"), ("SOXL", "NVDA"), ("TSLA", "QQQ"), ("SPY", "SOXL"), ("SOXL", "SOXS")]
HS = (1, 2)  # grid steps of 5 s


def load(day, sym):
    out = {}
    for r in columnar.dict_rows(os.path.join(ROOT, day, f"{sym}.csv"), recording=True):
        if r["session"] != "RTH":
            continue
        try:
            bid, ask = float(r["bid"]), float(r["ask"])
        except ValueError:
            continue
        if bid > 0 and ask > bid:
            out[int(float(r["ts"]) // 5)] = (bid, ask)
    return out


def corr(xs, ys):
    n = len(xs)
    if n < 50:
        return float("nan")
    mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs)); sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=False)) / (sx * sy) if sx and sy else float("nan")


data = {d: {s: load(d, s) for s in {x for p in PAIRS for x in p}} for d in DAYS}
for lead, fol in PAIRS:
    for h in HS:
        cors, X, Y, hs = [], [], [], []
        for d in DAYS:
            L, F = data[d][lead], data[d][fol]
            xs, ys = [], []
            for k, (lb, la) in L.items():
                if k - 1 in L and k in F and k + h in F and k - 1 in F:
                    lm0 = (L[k - 1][0] + L[k - 1][1]) / 2; lm1 = (lb + la) / 2
                    fm0 = (F[k][0] + F[k][1]) / 2; fm1 = (F[k + h][0] + F[k + h][1]) / 2
                    x = (lm1 - lm0) / lm0 * 1e4; y = (fm1 - fm0) / fm0 * 1e4
                    xs.append(x); ys.append(y); X.append(x); Y.append(y)
                    hs.append((F[k][1] - F[k][0]) / 2 / fm0 * 1e4)
            cors.append(corr(xs, ys))
        thr = sorted(abs(x) for x in X)[int(0.95 * len(X))] if X else 0
        top = [(1 if x > 0 else -1) * y for x, y in zip(X, Y, strict=False) if abs(x) >= thr and x != 0]
        mean_top = st.mean(top) if top else float("nan")
        hs_med = st.median(hs) if hs else float("nan")
        same = all(c > 0 for c in cors) or all(c < 0 for c in cors)
        ok = same and all(abs(c) >= 0.05 for c in cors) and mean_top >= hs_med
        print(f"{lead:>4}->{fol:<4} h={5*h:2d}s n={len(X):6d} corr/day " + " ".join(f"{c:+.3f}" for c in cors)
              + f" | top5% follower move {mean_top:+.2f} bp vs half-spread {hs_med:.2f} bp | {'PASS' if ok else 'fail'}")
