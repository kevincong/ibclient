"""H-PASS2: tune the passive-entry parameters on 11-23/24, judge once on 11-25/27 (rule in the research log).
Run from the repo root:  .venv/bin/python research/judges/pass_sweep.py"""
import itertools
import os
import os as _os
import sys as _sys
from bisect import bisect_right
from datetime import date

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
_sys.path.insert(0, _os.path.join(_ROOT, "backend"))  # backtest.*
DATA = _os.path.join(_ROOT, "backend", "backtest", "data")
from backtest.book import read, recorded  # noqa: E402

if not _os.path.isdir(_os.path.join(DATA, "book")):
    _sys.exit(f"no book recordings in {DATA}: run this in the checkout that has backend/backtest/data")

WINDOW, REFRACT, MAX_GAP = 5, 60.0, 3.0
FEE_BP = 1.0  # $1 + $1 on a $20k notional
TUNE = {date(2026, 11, 23), date(2026, 11, 24)}
JUDGE = {date(2026, 11, 25), date(2026, 11, 27)}


def signals(rows, enter, last_min):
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
        side = 1 if (m >= enter and r.imbalance >= last_min) else -1 if (m <= -enter and r.imbalance <= -last_min) else 0
        if side:
            last_sig = r.ts
            out.append((i, side))
    return out


def row_at(rows, times, t):
    j = bisect_right(times, t) - 1
    return rows[j] if j >= 0 and times[j] >= t - 6 else None


def trades(rows, times, enter, H, T, cap):
    res = []
    for i, side in signals(rows, enter, enter - 0.15):
        r = rows[i]
        mid = r.mid
        spread = (r.ask - r.bid) / mid * 1e4
        if cap and spread > cap:
            continue
        ex = row_at(rows, times, r.ts + H)
        if ex is None:
            continue
        px_agg = r.ask if side == 1 else r.bid
        ex_hs = (ex.ask - ex.bid) / 2 / mid * 1e4
        agg = side * (ex.mid - px_agg) / mid * 1e4 - ex_hs - FEE_BP
        px_p = r.bid if side == 1 else r.ask
        pas = None
        j = i + 1
        while j < len(rows) and rows[j].ts <= r.ts + T:
            q = rows[j]
            if (side == 1 and q.bid < px_p) or (side == -1 and q.ask > px_p):
                ef = row_at(rows, times, q.ts + H)
                if ef is not None:
                    pas = side * (ef.mid - px_p) / mid * 1e4 - (ef.ask - ef.bid) / 2 / mid * 1e4 - FEE_BP
                break
            j += 1
        res.append((agg, pas if pas is not None else 0.0, pas is not None))
    return res


def stats(rs):
    n = len(rs)
    if not n:
        return None
    return dict(n=n, agg=sum(a for a, _, _ in rs) / n, pas=sum(p for _, p, _ in rs) / n, fill=sum(f for *_, f in rs) / n)


def main():
    seen = {}
    for root in ("book", "book_ttr"):
        for d, s in recorded(os.path.join(DATA, root)):
            rows = read(d, s, os.path.join(DATA, root))
            if (d, s) not in seen or len(rows) > len(seen[(d, s)]):
                seen[(d, s)] = rows
    times = {k: [r.ts for r in v] for k, v in seen.items()}
    ENTERS, HS, TS, CAPS = (0.6, 0.7, 0.8), (30, 60, 120), (10, 30), (8, None)

    def run(grid, days, per_cell=False):
        e, h, t, c = grid
        rs, cells = [], {}
        for k, rows in seen.items():
            if k[0] in days:
                x = trades(rows, times[k], e, h, t, c)
                rs += x
                cells[k] = x
        return (rs, cells) if per_cell else rs

    tune = {}
    for g in itertools.product(ENTERS, HS, TS, CAPS):
        s = stats(run(g, TUNE))
        tune[g] = s
    print("TUNE grid (net bp per signal; passive vs aggressive; n; fill)")
    ranked = sorted((g for g in tune if tune[g] and tune[g]["n"] >= 25), key=lambda g: -tune[g]["pas"])
    for g in ranked[:8]:
        s = tune[g]
        print(f"  enter={g[0]} H={g[1]} T={g[2]} cap={g[3]}  n={s['n']} pas {s['pas']:+.2f} agg {s['agg']:+.2f} fill {s['fill']:.0%}")
    print(f"  ... {len(ranked)} of {len(tune)} variants had >= 25 signals; tune pas>0: {sum(tune[g]['pas'] > 0 for g in ranked)}")
    pick = ranked[0]
    print("PICK", pick)
    j = stats(run(pick, JUDGE))
    print(f"JUDGE pick: n={j['n']} pas {j['pas']:+.2f} agg {j['agg']:+.2f} fill {j['fill']:.0%}")
    e, h, t, c = pick
    for ne in (x for x in ENTERS if abs(ENTERS.index(x) - ENTERS.index(e)) == 1):
        s = stats(run((ne, h, t, c), JUDGE)); print(f"  neighbour enter={ne}: n={s['n']} pas {s['pas']:+.2f} agg {s['agg']:+.2f}")
    for nh in (x for x in HS if abs(HS.index(x) - HS.index(h)) == 1):
        s = stats(run((e, nh, t, c), JUDGE)); print(f"  neighbour H={nh}: n={s['n']} pas {s['pas']:+.2f} agg {s['agg']:+.2f}")
    _rs, cells = run(pick, JUDGE, per_cell=True)
    best = max(cells, key=lambda k: sum(p for _, p, _ in cells[k]))
    rest = [x for k, v in cells.items() if k != best for x in v]
    s = stats(rest)
    print(f"  without best symbol-day {best[1]} {best[0]}: n={s['n']} pas {s['pas']:+.2f} agg {s['agg']:+.2f}")
    print("ALL-DAY reference (pick settings, tune+judge):", stats(run(pick, TUNE | JUDGE)))
    print("FULL grid on JUDGE for the record (pas>0 count):", sum((stats(run(g, JUDGE)) or {"pas": -1})["pas"] > 0 for g in tune))


main()
