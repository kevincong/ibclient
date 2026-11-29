"""H-MM judge (pre-registered 2026-11-29; written BEFORE any tick file exists): Avellaneda-Stoikov two-sided quoting on SPY / QQQ.
Usage: mm_judge.py [--dir DIR] TUNE_DAY,... -- JUDGE_DAY,...     (run the judge ONCE, after H-QFILL's judge; days it did not use)
Needs tick_judge.py in the same folder (loader, grid, latency, session window).
Every 1 s (09:35-15:55 NY) the quoter keeps one resting limit buy and one sell of $100k each (a "lot"):
  fair = mid (MP = 0) or the microprice (bid*ask_size + ask*bid_size) / (bid_size + ask_size) (MP = 1)
  reservation r = fair - inv * K * sigma60, inv = signed lots held (-3..3), sigma60 = 60-s std of the 1-s mid changes * sqrt(60)
  buy at the highest cent strictly below r - HW, sell at the lowest cent strictly above r + HW, kept within
  [.., ask - 1 tick] / [bid + 1 tick, ..] (either side may improve a spread wider than a tick; neither crosses, and the
  two never share a price); no buy at inv >= 3, no sell at inv <= -3. A lot is a fixed share count per symbol-day,
  round($100k / the day's first mid), so inventory in lots is exactly inventory in shares.
  (K * sigma60 is a linear stand-in for Avellaneda-Stoikov's gamma * sigma^2 * (T - t); HW replaces their closed-form spread.)
An order whose price is unchanged keeps its place in the queue; a changed one is cancelled and posted again at the back (latency 0.25 s).
PESSIMISTIC fill (as H-QFILL): the displayed size at our price when posted is ahead of us and nothing ahead cancels; filled once prints at
our price consume that plus our size, or at once by a print through it. A price behind the touch has an unknown queue (deeper levels are
not in the tick data), so it fills only on a print through it; a price inside the spread is a new level, nothing ahead. One fill per order.
At 15:55 the position is closed as a taker. Fees: IBKR Fixed, $0.005/sh, min $1 per order, no rebate (the verdict uses these; Tiered
pricing passes exchange maker rebates through, so the table also prints GROSS bp per fill, before any fee, for context only).
Net = cash + inventory marked at the mid, after fees.
Revised 2026-11-29 before any tick file existed (fixed lot size, behind-touch queue, symmetric improvement; see registry R33).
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


def ahead(price, touch, size, side):
    """Shares ahead of a new order: the displayed size at the touch; none inside the spread; behind the touch the queue is
    unknown, so it is infinite (it fills only on a print through it)."""
    if abs(price - touch) < 1e-9:
        return size
    inside = price > touch if side > 0 else price < touch
    return 0.0 if inside else float("inf")


def consume(order, size, lot):
    """A print at our price eats the queue ahead, then us: True once our whole size has traded."""
    order[1] -= size
    return order[1] <= -lot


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
    lot = max(1, round(NOTIONAL / mid[0]))
    return dict(lot=lot, grid=grid, q=q, t=t, qi=qi, bid=bid, ask=ask, bs=bs, asz=asz, mid=mid, mp=mp, sigma=sigma, ti=ti)


def simulate(P, k, hw, use_mp):
    """-> (fills, equity per step, fees paid) for one symbol-day and one cell."""
    g, t, ti, lot = P["grid"], P["t"], P["ti"], P["lot"]
    fee1 = max(1.0, 0.005 * lot)
    cash, inv, fills, fees = 0.0, 0, 0, 0.0
    buy = sell = None  # resting orders: [price, ahead]
    eq = np.zeros(len(g))
    for s in range(len(g)):
        bid, ask, mid = P["bid"][s], P["ask"][s], P["mid"][s]
        fair = P["mp"][s] if use_mp else mid
        r = fair - inv * k * P["sigma"][s]
        want_b = None if inv >= MAXQ else min(ask - TICK, (np.ceil(round((r - hw) / TICK, 6)) - 1) * TICK)
        want_s = None if inv <= -MAXQ else max(bid + TICK, (np.floor(round((r + hw) / TICK, 6)) + 1) * TICK)
        if want_b is None or buy is None or abs(buy[0] - want_b) > 1e-9:
            buy = None if want_b is None else [want_b, ahead(want_b, bid, P["bs"][s], +1)]
        if want_s is None or sell is None or abs(sell[0] - want_s) > 1e-9:
            sell = None if want_s is None else [want_s, ahead(want_s, ask, P["asz"][s], -1)]
        a, b = ti[s], ti[s + 1] if s + 1 < len(ti) else ti[s]
        for tt in range(a, b):  # prints in the next second, after our orders are live
            px, sz = t[tt, 1], t[tt, 2]
            if buy is not None and px <= buy[0]:
                if px < buy[0] - 1e-9 or consume(buy, sz, lot):
                    cash -= buy[0] * lot + fee1; fees += fee1; inv += 1; fills += 1; buy = None
            if sell is not None and px >= sell[0]:
                if px > sell[0] + 1e-9 or consume(sell, sz, lot):
                    cash += sell[0] * lot - fee1; fees += fee1; inv -= 1; fills += 1; sell = None
        eq[s] = cash + inv * lot * mid
    if inv:  # flatten as a taker at the last quote, one order
        px = P["bid"][-1] if inv > 0 else P["ask"][-1]; f = max(1.0, 0.005 * lot * abs(inv))
        cash += inv * lot * px - f; fees += f; fills += abs(inv)
        eq[-1] = cash
    return fills, eq, fees


def stats(runs):
    """runs: [(fills, eq, fees)] -> (fills, net $, bp per fill, t over 5-min blocks, gross bp per fill)."""
    fills = sum(r[0] for r in runs)
    net = sum(r[1][-1] for r in runs)
    gross = net + sum(r[2] for r in runs)
    blocks = np.concatenate([np.diff(r[1][BLOCK - 1 :: BLOCK], prepend=0.0) for r in runs]) if runs else np.zeros(0)
    t = blocks.mean() / blocks.std(ddof=1) * np.sqrt(len(blocks)) if len(blocks) > 2 and blocks.std() > 0 else float("nan")
    bp = (lambda x: x / (fills * NOTIONAL) * 1e4 if fills else float("nan"))
    return fills, net, bp(net), t, bp(gross)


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
    print("sym K HW MP | tune: fills net$ bp/fill | judge: fills net$ bp/fill t gross | days net>0")
    best = {}
    for s in SYMS:
        for cell in CELLS:
            tu = stats([res[(s, cell, d)] for d in tune if res[(s, cell, d)]])
            ju = stats([res[(s, cell, d)] for d in judge if res[(s, cell, d)]])
            dp = sum(1 for d in judge if res[(s, cell, d)] and res[(s, cell, d)][1][-1] > 0)
            print(f"{s} {cell[0]:.1f} {cell[1]:.2f} {cell[2]} | {tu[0]:5d} {tu[1]:+9.0f} {tu[2]:+6.2f} | {ju[0]:5d} {ju[1]:+9.0f} {ju[2]:+6.2f} {ju[3]:+5.1f} {ju[4]:+6.2f} | {dp}/{len(judge)}")
            if tu[0] >= 100 and (s not in best or tu[2] > best[s][0]):
                best[s] = (tu[2], cell)
    print("\nPRE-REGISTERED PICK per symbol (best tune net bp per fill) and verdict:")
    for s, (tm, cell) in best.items():
        runs = [res[(s, cell, d)] for d in judge if res[(s, cell, d)]]
        ju = stats(runs); allpos = all(r[1][-1] > 0 for r in runs) and len(runs) == len(judge)
        ok = ju[0] >= 300 and ju[2] >= 0.3 and ju[3] >= 3 and allpos
        print(f"{s}: K={cell[0]} HW={cell[1]} MP={cell[2]} tune {tm:+.2f} -> judge fills={ju[0]} net=${ju[1]:+.0f} bp/fill={ju[2]:+.2f} t={ju[3]:+.1f} gross={ju[4]:+.2f} daysAllPos={allpos} => {'PASS' if ok else 'FAIL'}")
    if not best:
        print("no cell reached 100 tune fills => FAIL (no data)")


if __name__ == "__main__":
    main(sys.argv[1:])
