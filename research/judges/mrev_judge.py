"""H-1MREV / R43 (REGISTRY, registered 2026-12-05 16:0x; FAILED at tune the same day): fade extreme 1-minute moves at $1,500, cost-filtered ex ante.

Usage (repo root):
  python research/judges/mrev_judge.py --dry                 known-answer test on synthetic bars
  python research/judges/mrev_judge.py --stage tune          the 7 tune days, 4 variants, the pick
  python research/judges/mrev_judge.py --stage judge D1,..D5  the pick only, ONCE (marker file)
"""

import argparse
import json
import math
import os
import statistics as st
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "backend", "backtest", "data")
OUT = os.path.join(ROOT, "backend", "backtest", "results", "h1mrev")
TUNE = ["2026-11-25", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
sys.path.insert(0, os.path.join(ROOT, "backend"))
from backtest import columnar  # noqa: E402  (a data file reads the same as CSV or Parquet)

VARIANTS = [(k, h) for k in (3.0, 4.0) for h in (1, 3)]
SIZE, SHARE, LOOK, MIN_PRIOR, MIN_PRICE = 1500.0, 0.31, 30, 25, 5.0


def fee(shares: int) -> float:
    return max(1.0, 0.005 * shares)  # IBKR Fixed, one order


def load(sym: str, day: str):
    """({HH:MM: trades bar}, {HH:MM: spread}) of the day's RTH minutes, from scans_bars, else l2calib."""
    for folder in ("scans_bars", "l2calib"):
        t_path = os.path.join(DATA, folder, "1min", f"{sym}.csv")
        q_path = os.path.join(DATA, folder, "1min_bidask", f"{sym}.csv")
        if not (columnar.exists(t_path) and columnar.exists(q_path)):
            continue
        t = {r["date"][11:16]: r for r in columnar.dict_rows(t_path) if r["date"][:10] == day}
        if len(t) < 60:
            continue
        q = {r["date"][11:16]: float(r["close"]) - float(r["open"]) for r in columnar.dict_rows(q_path) if r["date"][:10] == day}
        return t, {m: s for m, s in q.items() if s > 0}
    return None, None


def universe(day: str) -> list[str]:
    rows = columnar.dict_rows(os.path.join(DATA, "scans", day, "TOP_TRADE_RATE.csv"), recording=True)
    return sorted({r["symbol"] for r in rows if r["rank"] != "-1" and "09:30" <= r["slot"] < "16:00"})


def minutes() -> list[str]:
    return [f"{h:02d}:{m:02d}" for h in range(9, 16) for m in range(60) if "09:30" <= f"{h:02d}:{m:02d}" < "16:00"]


def trades_for(t: dict, q: dict, k: float, h: int) -> tuple[list[dict], int]:
    """The day's trades of one name; unscored = events whose entry / exit bar or spread is missing."""
    mins = [m for m in minutes() if m in t]
    closes = [float(t[m]["close"]) for m in mins]
    rets = [math.log(closes[i] / closes[i - 1]) if closes[i - 1] > 0 and closes[i] > 0 else 0.0
            for i in range(1, len(closes))]
    out, unscored, busy_until = [], 0, -1
    for i in range(1, len(mins)):  # rets[i-1] = the return of minute mins[i]
        m = mins[i]
        if not ("09:45" <= m <= "15:44") or i <= busy_until or closes[i] < MIN_PRICE:
            continue
        prior = rets[max(0, i - 1 - LOOK):i - 1]
        if len(prior) < MIN_PRIOR:
            continue
        sd = st.pstdev(prior)
        r = rets[i - 1]
        if sd <= 0 or abs(r) <= k * sd or m not in q:
            continue
        px = closes[i]
        sh = max(1, math.floor(SIZE / px))
        cost_bp = 2 * fee(sh) / (sh * px) * 1e4 + q[m] / px * 1e4
        if not SHARE * abs(r) * 1e4 > cost_bp:
            continue
        side = -1 if r > 0 else 1  # fade
        if i + h >= len(mins) or mins[i + 1] not in q or mins[i + h] not in q:
            unscored += 1
            continue
        entry = float(t[mins[i + 1]]["open"]) + side * q[mins[i + 1]] / 2
        exit_ = float(t[mins[i + h]]["close"]) - side * q[mins[i + h]] / 2
        sh = max(1, math.floor(SIZE / entry))
        gross = side * (exit_ - entry) * sh
        net = gross - fee(sh) * 2
        out.append({"net": net, "bp": net / (sh * entry) * 1e4, "gross_bp": gross / (sh * entry) * 1e4})
        busy_until = i + h
    return out, unscored


def measure(days, variant, load_fn=load, universe_fn=universe) -> dict:
    k, h = variant
    per_day, allt, unscored, cover = {}, [], 0, {}
    for day in days:
        names = universe_fn(day)
        rows, with_bars = [], 0
        for sym in names:
            t, q = load_fn(sym, day)
            if not t:
                continue
            with_bars += 1
            tr, un = trades_for(t, q, k, h)
            rows += tr
            unscored += un
        cover[day] = f"{with_bars}/{len(names)}"
        if rows:
            per_day[day] = st.mean(x["bp"] for x in rows)
        allt += rows
    daily = list(per_day.values())
    mean = st.mean(daily) if daily else float("nan")
    sd = st.stdev(daily) if len(daily) > 1 else 0.0
    return {
        "variant": f"k{k:g} H{h}", "days": len(daily), "trades": len(allt), "unscored": unscored, "cover": cover,
        "mean": mean, "t": mean / (sd / math.sqrt(len(daily))) if sd > 0 else 0.0, "per_day": per_day,
        "usd": st.mean(x["net"] for x in allt) if allt else float("nan"),
        "gross": st.mean(x["gross_bp"] for x in allt) if allt else float("nan"),
        "median": st.median(x["bp"] for x in allt) if allt else float("nan"),
        "without_top_day": st.mean(sorted(daily)[:-1]) if len(daily) > 1 else float("nan"),
        "hit": sum(x["net"] > 0 for x in allt) / len(allt) if allt else float("nan"),
    }


def pick(results: dict):
    best = max(results, key=lambda v: results[v]["mean"])
    if not results[best]["mean"] > 0:
        return None
    k, h = best
    nb = [(4.0 if k == 3.0 else 3.0, h), (k, 3 if h == 1 else 1)]
    return best if all(results[v]["gross"] > 0 for v in nb) else None


def verdict(r: dict):
    daily = list(r["per_day"].values())
    checks = [
        ("mean net > 0, t >= 2", r["mean"] > 0 and r["t"] >= 2.0),
        ("> 0 on >= 3 of 5 days", sum(d > 0 for d in daily) >= 3),
        ("> 0 without the best day", r["without_top_day"] > 0),
        (">= 100 scored trades", r["trades"] >= 100),
    ]
    return all(ok for _, ok in checks), checks


def show(r: dict) -> None:
    print(f"{r['variant']:7} days {r['days']} trades {r['trades']:5} unscored {r['unscored']:4} | net {r['mean']:+7.1f} bp"
          f" t {r['t']:+5.2f} ${r['usd']:+6.2f}/trade median {r['median']:+7.1f} w/o top day {r['without_top_day']:+7.1f}"
          f" | gross {r['gross']:+7.1f} bp hit {r['hit']:.0%}")
    print("        per day:", {d[5:]: round(v, 1) for d, v in r["per_day"].items()})


def dry() -> None:
    """One name, $50, flat 1-minute returns of +-0.1% around 50 (sd 0.1%), then a +2% minute at 10:00 (> 4 sd,
    0.31 x 198 bp = 61 bp > cost 13.7 + 4.0 = 17.7 bp), then it gives back 1% over the next minute. Hand-computed."""
    t, q = {}, {}
    px = 50.0
    for i, m in enumerate(minutes()):
        if m == "10:00":
            px = 50.0 * 1.02
        elif m == "10:01":
            px = 50.0 * 1.02 * 0.99
        elif m > "10:01":
            pass
        else:
            px = 50.0 * (1.001 if i % 2 else 0.999)
        t[m] = {"open": px, "close": px}
        q[m] = 0.02  # $0.02 spread everywhere
    load_fn = lambda s, d: (t, q)  # noqa: E731
    one = lambda d: ["X"]  # noqa: E731
    r = measure(["2026-11-25"], (3.0, 1), load_fn, one)
    # the event is 10:00 (+1.98% vs 49.95). Entry: 10:01's open (50*1.02*0.99 = 50.49) - half spread (short: sell at
    # the bid side, -0.01); exit 10:01's close (50.49) + 0.01 (buy back at the ask). 29 shares at 50.48.
    assert r["trades"] == 1, r
    entry, exit_ = 50.49 - 0.01, 50.49 + 0.01
    sh = math.floor(1500 / entry)
    exp_net = -1 * (exit_ - entry) * sh - 2.0
    assert sh == 29 and abs(r["usd"] - exp_net) < 1e-6, (r["usd"], exp_net)
    # H=3: exit at 10:03's close: flat at 50.49 after 10:01, so the same prices
    assert abs(measure(["2026-11-25"], (3.0, 3), load_fn, one)["usd"] - exp_net) < 1e-6
    # k 4: the event is still > 4 sd (the prior sd is ~0.1%) -> one trade too
    assert measure(["2026-11-25"], (4.0, 1), load_fn, one)["trades"] == 1
    # a small minute (0.25%) never trades: below k sd... and below cost (0.31 x 25 = 7.75 bp)
    t2 = {m: dict(v) for m, v in t.items()}
    for m in t2:
        if m >= "10:00":  # a 0.25% step at 10:00, flat afterwards (no later jump back to 50.49)
            t2[m] = {"open": 50.0 * 1.0025, "close": 50.0 * 1.0025}
    r2 = measure(["2026-11-25"], (3.0, 1), lambda s, d: (t2, q), one)
    assert r2["trades"] == 0, r2
    print("dry: all known answers OK")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--stage", choices=("tune", "judge"))
    ap.add_argument("days", nargs="?")
    a = ap.parse_args()
    if a.dry:
        dry()
        return
    os.makedirs(OUT, exist_ok=True)
    pick_file, done = os.path.join(OUT, "tune_pick.json"), os.path.join(OUT, "judge_done.json")
    if a.stage == "tune":
        results = {v: measure(TUNE, v) for v in VARIANTS}
        print("coverage (names with bars / names):", results[VARIANTS[0]]["cover"])
        for v in VARIANTS:
            show(results[v])
        best = pick(results)
        print("PICK:", results[best]["variant"] if best else "none -> FAIL at tune (judge not run)")
        with open(pick_file, "w") as f:
            json.dump({"pick": best}, f)
        return
    if a.stage == "judge":
        if os.path.exists(done):
            sys.exit(f"the judge already ran: {done}")
        with open(pick_file) as f:
            best = json.load(f)["pick"]
        if not best:
            sys.exit("the tune FAILED: no judge")
        days = (a.days or "").split(",")
        if len(days) != 5:
            sys.exit("give the 5 judge days")
        r = measure(days, tuple(best))
        print("coverage:", r["cover"])
        show(r)
        ok, checks = verdict(r)
        for name, good in checks:
            print(f"  [{'x' if good else ' '}] {name}")
        print("VERDICT:", "PASS" if ok else "FAIL")
        with open(done, "w") as f:
            json.dump({"verdict": "PASS" if ok else "FAIL", "days": days, "result": r}, f, default=str)
        return
    ap.error("--dry or --stage")


if __name__ == "__main__":
    main()
