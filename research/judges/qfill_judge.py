"""H-QFILL judge (pre-registered 2026-11-28; written BEFORE any tick file exists): passive entry vs the H-TICK1 taker.
Usage: qfill_judge.py [--dir DIR] TUNE_DAY,... -- JUDGE_DAY,...     (run the judge ONCE, after H-TICK1's)
Needs tick_judge.py in the same folder (same signals, grid, refractory, fee, latency).
Entry: at g+LAT post a limit at OUR side of the touch (buy at the bid, sell at the ask), size = $100k/mid shares.
Cancel after 5 s, or when the touch moves away from us (buy: bid rises above our price; sell: ask falls below it).
PESSIMISTIC fill: we are last in the queue (displayed size at our price at post time ahead of us, no cancels ahead of us):
  filled once the cumulative size of prints at or through our price (buy: price <= limit; sell: price >= limit) reaches queue + our size.
OPTIMISTIC fill: the first print at or through our price.
Exit: taker, H s after the fill, at the opposite side (buy sells at the bid). Net bp = side*(exit-entry)/mid0 - fee (two orders,
$0.005/sh min $1, no rebate). Unfilled = a missed trade with 0 P&L, counted in the per-signal mean.
Taker comparison = H-TICK1's trade on the SAME signal events. PASS (per symbol, on the tune-picked cell by PESSIMISTIC net, n filled>=30 in tune):
judge pessimistic mean per signal >= taker + 0.2 bp AND >= +0.3 bp, filled >= 300, positive on every judge day."""
import sys
import numpy as np
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
_sys.path.insert(0, _os.path.join(_ROOT, "backend"))  # backtest.*
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # the sibling judges
DATA = _os.path.join(_ROOT, "backend", "backtest", "data")
from datetime import datetime
import tick_judge as J
from backtest import ticks as T
NY = J.NY; HS = J.HS; LAT = J.LAT; NOTIONAL = J.NOTIONAL; SYMS = J.SYMS; SIGNALS = J.SIGNALS
TIMEOUT = 5.0

def signals(day, root):
    """[(sym, signal, g, side)] using exactly tick_judge's signal definitions, and the loaded data."""
    d0 = datetime.fromisoformat(f"{day}T09:35:00").replace(tzinfo=NY).timestamp(); d1 = d0 + (15*60+55-(9*60+35))*60
    data = {s: J.load(day, s, root) for s in SYMS}
    for s in SYMS:
        if len(data[s][0]) < 100: return [], data, d1
    grid = np.arange(d0, d1, 1.0); out = []
    mids = {s: (q[:, 0], (q[:, 1] + q[:, 2]) / 2) for s, (q, t) in data.items()}
    for s in SYMS:
        q, t = data[s]; o = [x for x in SYMS if x != s][0]; qt = q[:, 0]
        imb = (q[:, 3] - q[:, 4]) / np.maximum(q[:, 3] + q[:, 4], 1); ci = np.concatenate([[0], np.cumsum(imb)])
        hi = np.searchsorted(qt, grid, side="right"); lo = np.searchsorted(qt, grid - 1, side="right"); n = hi - lo
        l1 = np.where(n > 0, (ci[hi] - ci[lo]) / np.maximum(n, 1), 0.0)
        if len(t):
            mi = np.clip(J.at(qt, None, t[:, 0]), 0, len(qt) - 1); mid = (q[mi, 1] + q[mi, 2]) / 2
            sv = np.sign(t[:, 1] - mid) * t[:, 2]
            cs = np.concatenate([[0], np.cumsum(sv)]); cv = np.concatenate([[0], np.cumsum(t[:, 2])])
            th = np.searchsorted(t[:, 0], grid, side="right"); tl = np.searchsorted(t[:, 0], grid - 5, side="right")
            vol = cv[th] - cv[tl]; fl = np.where((th - tl >= 5) & (vol > 0), (cs[th] - cs[tl]) / np.maximum(vol, 1), 0.0)
        else: fl = np.zeros(len(grid))
        ot, om = mids[o]
        a = om[np.clip(J.at(ot, None, grid), 0, len(om) - 1)]; b = om[np.clip(J.at(ot, None, grid - 1), 0, len(om) - 1)]
        ld = (a / b - 1) * 1e4
        sig = {"L1": np.where(np.abs(l1) >= 0.7, np.sign(l1), 0), "FLOW": np.where(np.abs(fl) >= 0.7, np.sign(fl), 0),
               "LEAD": np.where(np.abs(ld) >= 0.5, np.sign(ld), 0)}
        for name, sg in sig.items():
            last = {H: -1e9 for H in HS}
            for g, side in zip(grid, sg):
                if side == 0: continue
                for H in HS:
                    if g - last[H] < max(J.REFRACT, H + LAT): continue
                    last[H] = g; out.append((s, name, H, g, int(side)))
    return out, data, d1

def passive(q, t, post, side, size):
    """-> (pessimistic fill time or None, optimistic fill time or None, limit price, queue) for an order posted at `post`."""
    qt = q[:, 0]; i0 = J.at(qt, None, post)
    if i0 < 0: return None, None, 0, 0
    px = q[i0, 1] if side > 0 else q[i0, 2]; queue = q[i0, 3] if side > 0 else q[i0, 4]
    end = post + TIMEOUT
    j = np.searchsorted(qt, post, side="right"); k = np.searchsorted(qt, end, side="right")
    for m in range(j, k):  # first quote that moves the touch away from us ends the order
        if (side > 0 and q[m, 1] > px) or (side < 0 and q[m, 2] < px): end = qt[m]; break
    a = np.searchsorted(t[:, 0], post, side="left"); b = np.searchsorted(t[:, 0], end, side="right")
    seg = t[a:b]
    if not len(seg): return None, None, px, queue
    thr = (seg[:, 1] <= px) if side > 0 else (seg[:, 1] >= px)
    if not thr.any(): return None, None, px, queue
    opt = seg[thr][0, 0]; cum = np.cumsum(np.where(thr, seg[:, 2], 0)); need = queue + size
    hit = np.nonzero(cum >= need)[0]
    return (seg[hit[0], 0] if len(hit) else None), opt, px, queue

def day_cells(day, root):
    evs, data, d1 = signals(day, root); res = []
    for s, name, H, g, side in evs:
        q, t = data[s]; qt = q[:, 0]
        i0 = J.at(qt, None, g + LAT); i1 = J.at(qt, None, g + LAT + H)
        if i0 < 0 or i1 < 0 or qt[i1] > d1 + 60: continue
        mid0 = (q[i0, 1] + q[i0, 2]) / 2; sh = max(1, round(NOTIONAL / mid0)); fee = 2 * max(1.0, 0.005 * sh) / NOTIONAL * 1e4
        tk = side * ((q[i1, 1] - q[i0, 2]) if side > 0 else (q[i0, 1] - q[i1, 2])) / mid0 * 1e4 - fee
        pes, opt, px, queue = passive(q, t, g + LAT, side, sh)
        r = {"taker": tk}
        for key, ft in (("pess", pes), ("opt", opt)):
            if ft is None: r[key] = None; continue
            i2 = J.at(qt, None, ft + H)
            if i2 < 0 or qt[i2] > d1 + 60: r[key] = None; continue
            ex = q[i2, 1] if side > 0 else q[i2, 2]
            r[key] = side * (ex - px) / mid0 * 1e4 - fee
        res.append((s, name, H, day, r))
    return res

def agg(rows):  # rows of r dicts -> (events, filled_p, mean_p incl misses as 0, mean_o, mean_taker, fill rate p)
    n = len(rows)
    if not n: return (0, 0, np.nan, np.nan, np.nan, np.nan)
    p = [r["pess"] for r in rows]; o = [r["opt"] for r in rows]
    fp = sum(x is not None for x in p)
    return (n, fp, sum(x or 0 for x in p) / n, sum(x or 0 for x in o) / n, np.mean([r["taker"] for r in rows]), fp / n)

def main(argv):
    root = T.TICK_DIR
    if "--dir" in argv: i = argv.index("--dir"); root = argv[i + 1]; argv = argv[:i] + argv[i + 2:]
    k = argv.index("--"); tune = argv[:k][0].split(","); judge = argv[k + 1].split(",")
    ev = {d: day_cells(d, root) for d in tune + judge}
    def rows(days, key): return [r for d in days for (s, n, H, dd, r) in ev[d] if (s, n, H) == key]
    print("cell | tune: events filled pess opt taker fill% | judge: events filled pess opt taker fill% | days pess>0")
    best = {}
    for s in SYMS:
        for n in SIGNALS:
            for H in HS:
                key = (s, n, H); tu = agg(rows(tune, key)); ju = agg(rows(judge, key))
                dp = [agg(rows([d], key))[2] > 0 for d in judge]
                print(f"{s} {n:4s} {H:2d}s | {tu[0]:5d} {tu[1]:5d} {tu[2]:+5.2f} {tu[3]:+5.2f} {tu[4]:+5.2f} {tu[5]:4.0%} | "
                      f"{ju[0]:5d} {ju[1]:5d} {ju[2]:+5.2f} {ju[3]:+5.2f} {ju[4]:+5.2f} {ju[5]:4.0%} | {sum(dp)}/{len(judge)}")
                if tu[1] >= 30 and (s not in best or tu[2] > best[s][0]): best[s] = (tu[2], n, H)
    print("\nPRE-REGISTERED PICK per symbol (best tune PESSIMISTIC mean per signal) and verdict:")
    for s, (tm, n, H) in best.items():
        key = (s, n, H); ju = agg(rows(judge, key)); dp = all(agg(rows([d], key))[2] > 0 for d in judge)
        ok = ju[1] >= 300 and ju[2] >= 0.3 and ju[2] >= ju[4] + 0.2 and dp
        print(f"{s}: {n} {H}s tune {tm:+.2f} -> judge filled={ju[1]} pess={ju[2]:+.2f} taker={ju[4]:+.2f} opt={ju[3]:+.2f} daysAllPos={dp} => {'PASS' if ok else 'FAIL'}")

if __name__ == "__main__": main(sys.argv[1:])
