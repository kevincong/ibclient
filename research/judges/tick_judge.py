"""H-TICK1 judge (pre-registered 2026-11-28): SPY/QQQ tick signals vs a taker round trip at $100k.
Usage: tick_judge.py [--dir DIR] TUNE_DAY,... -- JUDGE_DAY,...     (days YYYY-MM-DD; run the judge ONCE)
Signals (fixed): L1 = mean top-of-book size imbalance over the last 1 s >= 0.7 (sign = side);
FLOW = Lee-Ready signed volume share over the last 5 s >= 0.7 with >= 5 prints; LEAD = the other name's
mid return over the last 1 s >= 0.5 bp (SPY<->QQQ). Horizons H = 1, 5, 30 s. Grid 1 s, 09:35-15:55 NY, no overlapping trades per signal and horizon (refractory max(5 s, H)).
Fill: latency 0.25 s, buy at the ask / sell at the bid of the then-current quote, exit H s later at the opposite side,
commission $0.005/sh min $1 per order at $100k. Net bp = side*(exit-entry)/mid - fee."""
import sys, os
import numpy as np
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
_sys.path.insert(0, _os.path.join(_ROOT, "backend"))  # backtest.*
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # the sibling judges
DATA = _os.path.join(_ROOT, "backend", "backtest", "data")
from backtest import ticks as T
from datetime import datetime
from zoneinfo import ZoneInfo
NY = ZoneInfo("America/New_York")
HS = (1, 5, 30); LAT = 0.25; NOTIONAL = 1e5; REFRACT = 5.0
SIGNALS = ("L1", "FLOW", "LEAD"); SYMS = ("SPY", "QQQ")

def load(day, sym, root):
    q = T.read(day, sym, "quotes", root); t = T.read(day, sym, "trades", root)
    qa = np.array([[r["ts"], r["bid"], r["ask"], r["bid_size"], r["ask_size"]] for r in q]) if q else np.zeros((0, 5))
    ta = np.array([[r["ts"], r["price"], r["size"]] for r in t if r["unreported"] == 0]) if t else np.zeros((0, 3))
    ok = (qa[:, 2] > qa[:, 1]) if len(qa) else []
    return qa[ok] if len(qa) else qa, ta

def at(ts_arr, vals, t):  # last value at or before t
    i = np.searchsorted(ts_arr, t, side="right") - 1
    return i

def day_events(day, root):
    d0 = datetime.fromisoformat(f"{day}T09:35:00").replace(tzinfo=NY).timestamp(); d1 = d0 + (15*60+55-(9*60+35))*60
    data = {s: load(day, s, root) for s in SYMS}
    grid = np.arange(d0, d1, 1.0); out = []
    mids = {}
    for s, (q, t) in data.items():
        if len(q) < 100: return []
        mids[s] = (q[:, 0], (q[:, 1] + q[:, 2]) / 2)
    for s in SYMS:
        q, t = data[s]; o = [x for x in SYMS if x != s][0]
        qt = q[:, 0]
        imb = (q[:, 3] - q[:, 4]) / np.maximum(q[:, 3] + q[:, 4], 1)
        ci = np.concatenate([[0], np.cumsum(imb)])
        # L1: mean imbalance over quote ticks in (t-1, t]
        hi = np.searchsorted(qt, grid, side="right"); lo = np.searchsorted(qt, grid - 1, side="right")
        n = hi - lo; l1 = np.where(n > 0, (ci[hi] - ci[lo]) / np.maximum(n, 1), 0.0)
        # FLOW: Lee-Ready vs prevailing mid, last 5 s
        if len(t):
            mi = at(qt, None, t[:, 0]); mi = np.clip(mi, 0, len(qt) - 1)
            mid = (q[mi, 1] + q[mi, 2]) / 2
            sign = np.sign(t[:, 1] - mid); sv = sign * t[:, 2]
            cs = np.concatenate([[0], np.cumsum(sv)]); cv = np.concatenate([[0], np.cumsum(t[:, 2])]); cn = np.arange(len(t) + 1)
            th = np.searchsorted(t[:, 0], grid, side="right"); tl = np.searchsorted(t[:, 0], grid - 5, side="right")
            vol = cv[th] - cv[tl]; fl = np.where((th - tl >= 5) & (vol > 0), (cs[th] - cs[tl]) / np.maximum(vol, 1), 0.0)
        else: fl = np.zeros(len(grid))
        # LEAD: other name's 1 s mid return in bp
        ot, om = mids[o]
        a = om[np.clip(at(ot, None, grid), 0, len(om) - 1)]; b = om[np.clip(at(ot, None, grid - 1), 0, len(om) - 1)]
        ld = (a / b - 1) * 1e4
        sig = {"L1": np.where(np.abs(l1) >= 0.7, np.sign(l1), 0), "FLOW": np.where(np.abs(fl) >= 0.7, np.sign(fl), 0),
               "LEAD": np.where(np.abs(ld) >= 0.5, np.sign(ld), 0)}
        for name, sg in sig.items():
            lastH = {H: -1e9 for H in HS}
            for g, side in zip(grid, sg):
                if side == 0: continue
                for H in HS:
                    if g - lastH[H] < max(REFRACT, H + LAT): continue  # no overlapping trades: t-stats stay honest
                    lastH[H] = g
                    i0 = at(qt, None, g + LAT); i1 = at(qt, None, g + LAT + H)
                    if i0 < 0 or i1 < 0 or qt[i1] > d1 + 60: continue
                    bid0, ask0, bid1, ask1 = q[i0, 1], q[i0, 2], q[i1, 1], q[i1, 2]
                    mid0 = (bid0 + ask0) / 2
                    gross = side * ((bid1 - ask0) if side > 0 else (bid0 - ask1)) / mid0 * 1e4
                    sh = max(1, round(NOTIONAL / mid0)); fee = 2 * max(1.0, 0.005 * sh) / NOTIONAL * 1e4
                    out.append((s, name, H, day, gross - fee))
    return out

def summarize(evs):
    cells = {}
    for s, n, H, d, x in evs: cells.setdefault((s, n, H), {}).setdefault(d, []).append(x)
    return cells

def main(argv):
    root = T.TICK_DIR
    if "--dir" in argv: i = argv.index("--dir"); root = argv[i + 1]; argv = argv[:i] + argv[i + 2:]
    k = argv.index("--"); tune = argv[:k][0].split(","); judge = argv[k + 1].split(",")
    ev = {d: day_events(d, root) for d in tune + judge}
    def stats(days, key):
        xs = [x for d in days for x in summarize(ev[d]).get(key, {}).get(d, [])]
        a = np.array(xs); return (len(a), a.mean() if len(a) else float("nan"), a.mean() / (a.std(ddof=1) / len(a) ** .5) if len(a) > 2 and a.std() > 0 else float("nan"))
    print("cell (symbol, signal, H): tune n/mean net bp | judge n/mean/t | judge days positive")
    best = {}
    for s in SYMS:
        for n in SIGNALS:
            for H in HS:
                tn, tm, _ = stats(tune, (s, n, H)); jn, jm, jt = stats(judge, (s, n, H))
                pos = [np.mean(summarize(ev[d]).get((s, n, H), {}).get(d, [np.nan])) > 0 for d in judge]
                print(f"{s} {n:4s} {H:2d}s  {tn:5d} {tm:+6.2f} | {jn:5d} {jm:+6.2f} {jt:+5.1f} | {sum(pos)}/{len(judge)}")
                if tn >= 300 and (s not in best or tm > best[s][0]): best[s] = (tm, n, H)
    print("\nPRE-REGISTERED PICK per symbol (best tune mean net, n>=300) and verdict (judge mean >= +0.3 bp, n>=300, t>=3, every judge day positive):")
    for s, (tm, n, H) in best.items():
        jn, jm, jt = stats(judge, (s, n, H)); pos = all(np.mean(summarize(ev[d]).get((s, n, H), {}).get(d, [np.nan])) > 0 for d in judge)
        print(f"{s}: {n} {H}s tune {tm:+.2f} -> judge n={jn} mean={jm:+.2f} t={jt:+.1f} daysAllPos={pos}  =>", "PASS" if (jn >= 300 and jm >= 0.3 and jt >= 3 and pos) else "FAIL")

if __name__ == "__main__": main(sys.argv[1:])
