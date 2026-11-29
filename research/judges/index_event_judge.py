"""H-IDX judge (pre-registered 2026-11-29, written BEFORE any event return was read): S&P 500 index changes.
Usage (repo root):  .venv/bin/python research/judges/index_event_judge.py --list            tickers to fetch (no returns read)
                    (--members CSV: another membership file, for the tests)
                    .venv/bin/python research/judges/index_event_judge.py [--data DIR]       the verdict (run ONCE)
Data: backend/backtest/data/sp500/components.csv (point-in-time membership, fja05680, pinned in SOURCE.txt) and daily
ADJUSTED bars <DIR>/1day/<SYMBOL>.csv of every event name and SPY (default DIR backend/backtest/data/sp500px).

Events: a ticker that enters (addition) or leaves (deletion) the member list between two snapshots. The dataset has the
date a change shows (the first day as / no longer a member), not the announcement date: day 0 = the last trading day
before it (the close index funds trade at). A rename shows as one addition and one deletion on the same date: such a
pair whose day-0 closes agree within 0.5% is the same company and both events are dropped.
Excess return over N trading days: R_N = C[+N] / C[0] - (SPY[+N] / SPY[0]) (both adjusted closes), in bp.
  A (additions, the post-inclusion reversal): short the name against SPY at the day-0 close, net = -R_N - COST
  B (deletions, the post-deletion rebound): long the name against SPY at the day-0 close, net = R_N - COST
  COST = 15 bp per event (both legs, in and out, at about $5k: commissions + half-spreads)
One observation per event date per side (the mean of that date's events): changes cluster on rebalance dates.
TUNE = day 0 before 2015-01-01 (from the first date with bars, at the earliest 2001); JUDGE = 2015-01-01..2026-08-18, ONCE.
Pick per side the N in (5, 10, 20) with the highest tune mean net whose neighbour N(s) also have tune mean net > 0;
none qualifies -> that side FAILS untested. PASS (per side, judge, at the picked N): mean net > 0 and t >= 2.0 over
date observations, >= 100 events, mean net > 0 in >= 60% of the judge years with >= 3 events, and the mean net with
the 5 best dates removed still > 0. Variants: 6 (2 sides x 3 N): the first test of the index-change EVENTS; the
daily price set (sp500px) carries 28 earlier variants (PEAD, low-vol, equal-weight members), so discount a pass.
Reported: coverage (events priced / all), by-year means, gross and net. IB has no bars for delisted names (acquired
deletions, some renamed tickers), and a reused ticker can price another company: read the coverage before the verdict."""
import csv
import math
import os
import statistics as st
import sys
from bisect import bisect_left
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MEMBERS = os.path.join(ROOT, "backend", "backtest", "data", "sp500", "components.csv")
DATA = os.path.join(ROOT, "backend", "backtest", "data", "sp500px")
NS, COST, SPLIT, END, FIRST = (5, 10, 20), 15.0, "2015-01-01", "2026-08-18", "2001-01-01"
RENAME_TOL = 0.005


def events(path=MEMBERS):
    """[(date the change shows, ticker, 'add' | 'del')] from 2001 on."""
    out, prev = [], None
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            cur = set(r["tickers"].split(","))
            if prev is not None and r["date"] >= FIRST:
                out += [(r["date"], t, "add") for t in sorted(cur - prev)]
                out += [(r["date"], t, "del") for t in sorted(prev - cur)]
            prev = cur
    return out


def closes(sym, data):
    p = os.path.join(data, "1day", f"{sym}.csv")
    if not os.path.exists(p):
        return None
    with open(p, newline="") as f:
        rows = [(r["date"][:10], float(r["close"])) for r in csv.DictReader(f) if r.get("close")]
    return dict(rows) if rows else None


def tstat(xs):
    if len(xs) < 3:
        return float("nan")
    sd = st.stdev(xs)
    return st.mean(xs) / (sd / math.sqrt(len(xs))) if sd > 0 else float("nan")


def main(argv):
    members = argv[argv.index("--members") + 1] if "--members" in argv else MEMBERS
    evs = events(members)
    if "--list" in argv:
        print(" ".join(sorted({t for _, t, _ in evs} | {"SPY"})))
        return
    data = argv[argv.index("--data") + 1] if "--data" in argv else DATA
    spy = closes("SPY", data)
    if not spy:
        sys.exit(f"no SPY bars in {data}/1day")
    cal = sorted(spy)
    px = {}
    rows = []  # (side, day0, ticker, {N: R_N bp})
    for d, t, kind in evs:
        i = bisect_left(cal, d) - 1  # day 0: the last trading day before the change shows
        if i < 0 or i + max(NS) >= len(cal) or cal[i] > END:
            continue
        if t not in px:
            px[t] = closes(t, data)
        c = px[t]
        d0 = cal[i]
        if not c or d0 not in c or any(cal[i + n] not in c for n in NS):
            rows.append(("A" if kind == "add" else "B", d0, t, None))
            continue
        r = {n: (c[cal[i + n]] / c[d0] - spy[cal[i + n]] / spy[d0]) * 1e4 for n in NS}
        rows.append(("A" if kind == "add" else "B", d0, t, r))
    # renames: an addition and a deletion with the same day 0 and the same close
    by_day = defaultdict(list)
    for k, (side, d0, t, r) in enumerate(rows):
        by_day[d0].append(k)
    drop = set()
    for ks in by_day.values():
        adds = [k for k in ks if rows[k][0] == "A" and px.get(rows[k][2]) and rows[k][1] in px[rows[k][2]]]
        dels = [k for k in ks if rows[k][0] == "B" and px.get(rows[k][2]) and rows[k][1] in px[rows[k][2]]]
        for a in adds:
            for b in dels:
                ca, cb = px[rows[a][2]][rows[a][1]], px[rows[b][2]][rows[b][1]]
                if abs(ca / cb - 1) <= RENAME_TOL:
                    drop |= {a, b}
    print(f"events 2001+ {len(evs)}; renames dropped {len(drop)}")
    verdict = {}
    for side, name, sign in (("A", "additions (short vs SPY)", -1), ("B", "deletions (long vs SPY)", +1)):
        mine = [rows[k] for k in range(len(rows)) if rows[k][0] == side and k not in drop]
        priced = [x for x in mine if x[3] is not None]
        print(f"\n{side} {name}: {len(mine)} events, priced {len(priced)} ({len(priced) / max(len(mine), 1):.0%})")

        def obs(part, n):
            days = defaultdict(list)
            for _, d0, _, r in part:
                days[d0].append(sign * r[n] - COST)
            return {d: st.mean(v) for d, v in days.items()}

        tune = [x for x in priced if x[1] < SPLIT]
        judge = [x for x in priced if SPLIT <= x[1] <= END]
        print(f"  tune {len(tune)} events from {min((x[1] for x in tune), default='-')}, judge {len(judge)}")
        tmean = {}
        for n in NS:
            o = obs(tune, n)
            tmean[n] = st.mean(o.values()) if o else float("nan")
            print(f"  tune N={n:2d}: dates {len(o):3d} mean net {tmean[n]:+7.1f} bp  t {tstat(list(o.values())):+5.2f}"
                  f"  gross {tmean[n] + COST:+7.1f}")
        ok = [n for i, n in enumerate(NS) if tmean[n] > 0
              and all(tmean[m] > 0 for m in NS[max(i - 1, 0): i + 2] if m != n)]
        if not ok:
            verdict[side] = "FAIL (no N with a positive tune mean and positive neighbours; judge not run)"
            print(f"  => {verdict[side]}")
            continue
        n = max(ok, key=lambda m: tmean[m])
        o = obs(judge, n)
        vals = list(o.values())
        years = defaultdict(list)
        for d, v in o.items():
            years[d[:4]].append(v)
        counted = {y: st.mean(v) for y, v in years.items() if len(v) >= 3}
        pos_years = sum(1 for v in counted.values() if v > 0) / max(len(counted), 1)
        trimmed = sorted(vals)[:-5]
        mean, t = (st.mean(vals) if vals else float("nan")), tstat(vals)
        tmean_trim = st.mean(trimmed) if trimmed else float("nan")
        print(f"  PICK N={n}: judge dates {len(vals)} events {len(judge)} mean net {mean:+.1f} bp t {t:+.2f}; "
              f"years positive {pos_years:.0%} of {len(counted)}; without the 5 best dates {tmean_trim:+.1f}")
        print("  judge by year: " + ", ".join(f"{y} {v:+.0f}" for y, v in sorted(counted.items())))
        passed = mean > 0 and t >= 2.0 and len(judge) >= 100 and pos_years >= 0.6 and tmean_trim > 0
        verdict[side] = "PASS" if passed else "FAIL"
        print(f"  => {verdict[side]}")
    print("\nPRE-REGISTERED VERDICT: " + "; ".join(f"{s} {v}" for s, v in verdict.items()))


if __name__ == "__main__":
    main(sys.argv[1:])
