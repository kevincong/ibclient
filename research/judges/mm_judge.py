"""H-MM judge (pre-registered 2026-11-29; written BEFORE any tick file exists): Avellaneda-Stoikov two-sided quoting on SPY / QQQ.
Usage: mm_judge.py [--dir DIR] TUNE_DAY,... -- JUDGE_DAY,...     (run the judge ONCE, after H-QFILL's judge; days it did not use)
Needs tick_judge.py in the same folder (loader, grid, latency, session window).
Every 1 s (09:35-15:55 NY) the quoter keeps one resting limit buy and one sell of $100k each (a "lot"):
  fair = mid (MP = 0) or the microprice (bid*ask_size + ask*bid_size) / (bid_size + ask_size) (MP = 1)
  reservation r = fair - inv * K * sigma60, inv = signed lots held (-3..3), sigma60 = 60-s std of the 1-s mid changes * sqrt(60)
  buy at min(bid, floor(r - HW)), sell at max(bid + 1 tick, ceil(r + HW)), cents; no buy at inv >= 3, no sell at inv <= -3.
An order whose price is unchanged keeps its place in the queue; a changed one is cancelled and posted again at the back (latency 0.25 s).
PESSIMISTIC fill (as H-QFILL): the displayed size at our price when posted is ahead of us and nothing ahead cancels; filled once prints at
our price consume that plus our size, or at once by a print through it (a price behind the touch has nothing ahead). One fill per order.
At 15:55 the position is closed as a taker. Fees $0.005/sh, min $1 per order, no rebate. Net = cash + inventory marked at the mid, after fees.
Grid on tune: K in (0, 0.5, 1) x HW in (0, 0.01) x MP in (0, 1) = 12 cells. The cell with the best tune net bp per fill (>= 100 fills) is judged.
PASS (per symbol, on the judge days): net bp per fill >= +0.3, fills >= 300, t >= 3 over 5-minute blocks of net P&L, net > 0 on every judge day."""
import os as _os
import sys
import sys as _sys

import numpy as np

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
_sys.path.insert(0, _os.path.join(_ROOT, "backend"))  # backtest.*
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # the sibling judges
from datetime import datetime

import tick_judge as J
from backtest import ticks as T

NY, LAT, NOTIONAL, SYMS = J.NY, J.LAT, J.NOTIONAL, J.SYMS
MAXQ, TICK, BLOCK = 3, 0.01, 300
CELLS = [(k, hw, mp) for k in (0.0, 0.5, 1.0) for hw in (0.0, 0.01) for mp in (0, 1)]


def fee(px):
    return max(1.0, 0.005 * max(1, round(NOTIONAL / px)))


def consume(order, size):
    """A print at our price eats the queue ahead, then us: True once our whole size has traded."""
    order[1] -= size
    return order[1] <= -round(NOTIONAL / order[0])


def prep(day, sym, root):
    """Per-second arrays of the day for one symbol, or None when the data is too thin."""
    d0 = datetime.fromisoformat(f"{day}T09:35:00").replace(tzinfo=NY).timestamp()
    grid = d0 + np.arange(0, (15 * 60 + 55 - (9 * 60 + 35)) * 60, 1.0)
    q, t = J.load(day, sym, root)
    if len(q) < 100:
        return None
    qi = np.clip(np.searchsorted(q[:, 0], grid, side="right") - 1, 0, len(q) - 1)
    bid, ask, bs, asz = q[qi, 1], q[qi, 2], q[qi, 3], q[qi, 4]
    mid = (bid + ask) / 2
    d = np.diff(mid, prepend=mid[0])
    c1, c2 = np.concatenate([[0], np.cumsum(d)]), np.concatenate([[0], np.cumsum(d * d)])
    n = np.arange(len(grid)) + 1
    lo = np.maximum(n - 60, 0)
    m = n - lo
    var = (c2[n] - c2[lo]) / m - ((c1[n] - c1[lo]) / m) ** 2
    sigma = np.sqrt(np.maximum(var, 0)) * np.sqrt(60)
    mp = (bid * asz + ask * bs) / np.maximum(bs + asz, 1)
    ti = np.searchsorted(t[:, 0], grid + LAT, side="right") if len(t) else np.zeros(len(grid) + 1, int)
    return dict(grid=grid, q=q, t=t, qi=qi, bid=bid, ask=ask, bs=bs, asz=asz, mid=mid, mp=mp, sigma=sigma, ti=ti)


def simulate(P, k, hw, use_mp):
    """-> (fills, equity per step) for one symbol-day and one cell."""
    g, t, q, ti = P["grid"], P["t"], P["q"], P["ti"]
    cash, inv, fills = 0.0, 0, 0
    buy = sell = None  # resting orders: [price, ahead]
    eq = np.zeros(len(g))
    for s in range(len(g)):
        bid, ask, mid = P["bid"][s], P["ask"][s], P["mid"][s]
        fair = P["mp"][s] if use_mp else mid
        r = fair - inv * k * P["sigma"][s]
        want_b = None if inv >= MAXQ else min(bid, np.floor(round((r - hw) / TICK, 6)) * TICK)
        want_s = None if inv <= -MAXQ else max(bid + TICK, np.ceil(round((r + hw) / TICK, 6)) * TICK)
        if want_b is None or buy is None or abs(buy[0] - want_b) > 1e-9:
            buy = None if want_b is None else [want_b, P["bs"][s] if abs(want_b - bid) < 1e-9 else 0.0]
        if want_s is None or sell is None or abs(sell[0] - want_s) > 1e-9:
            sell = None if want_s is None else [want_s, P["asz"][s] if abs(want_s - ask) < 1e-9 else 0.0]
        a, b = ti[s], ti[s + 1] if s + 1 < len(ti) else ti[s]
        for tt in range(a, b):  # prints in the next second, after our orders are live
            px, sz = t[tt, 1], t[tt, 2]
            if buy is not None and px <= buy[0]:
                if px < buy[0] - 1e-9 or consume(buy, sz):
                    cash -= buy[0] * round(NOTIONAL / buy[0]) + fee(buy[0]); inv += 1; fills += 1; buy = None
            if sell is not None and px >= sell[0]:
                if px > sell[0] + 1e-9 or consume(sell, sz):
                    cash += sell[0] * round(NOTIONAL / sell[0]) - fee(sell[0]); inv -= 1; fills += 1; sell = None
        sh = round(NOTIONAL / mid)
        eq[s] = cash + inv * sh * mid
    if inv:  # flatten as a taker at the last quote
        px = P["bid"][-1] if inv > 0 else P["ask"][-1]; sh = round(NOTIONAL / px) * abs(inv)
        cash += np.sign(inv) * px * sh - abs(inv) * fee(px); fills += abs(inv)
        eq[-1] = cash
    return fills, eq


def stats(runs):
    """runs: [(fills, eq)] -> (fills, net $, bp per fill, t over 5-min blocks)."""
    fills = sum(f for f, _ in runs)
    net = sum(e[-1] for _, e in runs)
    blocks = np.concatenate([np.diff(e[BLOCK - 1 :: BLOCK], prepend=0.0) for _, e in runs]) if runs else np.zeros(0)
    t = blocks.mean() / blocks.std(ddof=1) * np.sqrt(len(blocks)) if len(blocks) > 2 and blocks.std() > 0 else float("nan")
    return fills, net, (net / (fills * NOTIONAL) * 1e4 if fills else float("nan")), t


def main(argv):
    root = T.TICK_DIR
    if "--dir" in argv:
        i = argv.index("--dir"); root = argv[i + 1]; argv = argv[:i] + argv[i + 2:]
    k = argv.index("--"); tune = argv[:k][0].split(","); judge = argv[k + 1].split(",")
    prepped = {(d, s): prep(d, s, root) for d in tune + judge for s in SYMS}
    res = {}
    for s in SYMS:
        for cell in CELLS:
            for d in tune + judge:
                P = prepped[(d, s)]
                res[(s, cell, d)] = simulate(P, *cell) if P else None
    print("sym K HW MP | tune: fills net$ bp/fill | judge: fills net$ bp/fill t | days net>0")
    best = {}
    for s in SYMS:
        for cell in CELLS:
            tu = stats([res[(s, cell, d)] for d in tune if res[(s, cell, d)]])
            ju = stats([res[(s, cell, d)] for d in judge if res[(s, cell, d)]])
            dp = sum(1 for d in judge if res[(s, cell, d)] and res[(s, cell, d)][1][-1] > 0)
            print(f"{s} {cell[0]:.1f} {cell[1]:.2f} {cell[2]} | {tu[0]:5d} {tu[1]:+9.0f} {tu[2]:+6.2f} | {ju[0]:5d} {ju[1]:+9.0f} {ju[2]:+6.2f} {ju[3]:+5.1f} | {dp}/{len(judge)}")
            if tu[0] >= 100 and (s not in best or tu[2] > best[s][0]):
                best[s] = (tu[2], cell)
    print("\nPRE-REGISTERED PICK per symbol (best tune net bp per fill) and verdict:")
    for s, (tm, cell) in best.items():
        runs = [res[(s, cell, d)] for d in judge if res[(s, cell, d)]]
        ju = stats(runs); allpos = all(r[1][-1] > 0 for r in runs) and len(runs) == len(judge)
        ok = ju[0] >= 300 and ju[2] >= 0.3 and ju[3] >= 3 and allpos
        print(f"{s}: K={cell[0]} HW={cell[1]} MP={cell[2]} tune {tm:+.2f} -> judge fills={ju[0]} net=${ju[1]:+.0f} bp/fill={ju[2]:+.2f} t={ju[3]:+.1f} daysAllPos={allpos} => {'PASS' if ok else 'FAIL'}")
    if not best:
        print("no cell reached 100 tune fills => FAIL (no data)")


if __name__ == "__main__":
    main(sys.argv[1:])
