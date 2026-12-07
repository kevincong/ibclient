"""H-GIVEBACK / R45 (REGISTRY, registered 2026-12-06 before any of its data): does price recover after
top trade rate's stop / trail closes a give-back trade? Kaminski & Lo (2014), "When do stop-loss rules
stop losses?": a stop adds expected return only when returns persist after the loss; if the price comes
back after the exit, the trail was paying for noise.

Trades: top trade rate's journal (backend/algo/logs/top_trade_rate_journal.csv), in time order, entered
in the regular session on days >= 2026-12-07, closed by a stop or trail (EXITS), exit before 15:40, a
give-back as backtest/exits.py defines it: the best price between entry and exit got past the cost
line (entry + both commissions + the entry bar's half spread + 2 bp), and the trade ended a loss
(journal net_pnl < 0). Bars: backtest/data/ttr_5s (python -m backtest exits fetch), 1-min ttr_dyn
where those end (exits.day_path).

Measure: post-exit move = the mid (BID_ASK bar: (avg bid + avg ask) / 2) of the last bar at or before
exit + 15 min, no more than 30 s before it, vs the journal's exit fill, signed by the trade's side, bp.
Positive = price went back the trade's way after the exit. 5 min is reported, not judged.

Rule: the first 40 scored trades. PASS if the mean 15-min move > +25 bp (about the round-trip cost at
$800 on IBKR Fixed) with t >= 2: the exits pay for noise; a wider trail / later arm is then its own
row. Otherwise FAIL: the trail catches real reversals and stays. Fewer than 40 trades: no verdict
(the judge waits). One judge run (marker file); --peek counts the trades without measuring them.

Usage (repo root):
  python research/judges/giveback.py --dry      known-answer test on synthetic trades and bars
  python research/judges/giveback.py --peek     how many qualifying trades exist so far (no prices read)
  python research/judges/giveback.py --judge    the verdict, ONCE
"""

import argparse
import csv
import json
import math
import os
import statistics as st
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(ROOT, "backend", "backtest", "results", "hgiveback")
sys.path.insert(0, os.path.join(ROOT, "backend"))
from backtest import columnar, exits  # noqa: E402

from app.core.costs import BREAKEVEN_SLIPPAGE_BPS, commission  # noqa: E402

FIRST_DAY = "2026-12-07"
LAST_EXIT = "15:40:00"
EXITS = {"stop", "breakeven-stop", "trail", "soft-stop", "soft-trail"}
N, HURDLE_BP, MIN_T = 40, 25.0, 2.0
HORIZONS = (5, 15)  # minutes; 15 is judged
MAX_STALE_S = 30


def _secs(hms: str) -> int:
    h, m, s = map(int, hms[:8].split(":"))
    return h * 3600 + m * 60 + s


def _hms(s: int) -> str:
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def candidates(logs_dir: str) -> list[dict]:
    """Journal trades that qualify before any price is read (side, session, exit kind and time, loss)."""
    with open(os.path.join(logs_dir, "top_trade_rate_journal.csv")) as f:
        rows = list(csv.DictReader(f))
    out = [
        r
        for r in rows
        if r["date"] >= FIRST_DAY
        and "09:30:00" <= r["entry_time"][:8] < "16:00:00"
        and r["exit_time"][:8] < LAST_EXIT
        and r["reason"] in EXITS
        and r["net_pnl"]
        and float(r["net_pnl"]) < 0
    ]
    return sorted(out, key=lambda r: (r["date"], r["entry_time"]))


def quotes(symbol: str, day: str, five_sec_dir: str) -> dict[int, float]:
    """{seconds of day: mid} from the 5-s BID_ASK bars."""
    path = os.path.join(five_sec_dir, day, f"{symbol}_bid_ask.csv")
    if not columnar.exists(path):
        return {}
    return {
        _secs(r["date"][11:19]): (float(r["open"]) + float(r["close"])) / 2
        for r in columnar.dict_rows(path)
        if r["date"][:10] == day
    }


def mid_at(q: dict[int, float], t: int) -> float | None:
    best = max((s for s in q if t - MAX_STALE_S <= s <= t), default=None)
    return q[best] if best is not None else None


def score(trade: dict, five_sec_dir: str, minute_dir: str) -> tuple[dict | None, str]:
    """(the trade's measures, '') or (None, why it isn't scored)."""
    side = 1 if trade["side"] == "long" else -1
    day, sym = trade["date"], trade["symbol"]
    entry, exit_px = float(trade["entry_price"]), float(trade["exit_price"])
    shares = int(float(trade["shares"]))
    path = exits.day_path(sym, day, five_sec_dir, minute_dir)
    t0, t1 = f"{day} {trade['entry_time'][:8]}", f"{day} {trade['exit_time'][:8]}"
    first = max((i for i, b in enumerate(path) if b.ts <= t0), default=None)
    if first is None or not shares:
        return None, "no bars at entry"
    held = [b for b in path[first:] if b.ts <= t1]
    cost_line = entry + side * (
        2 * commission(shares, entry) / shares
        + held[0].half_spread
        + entry * BREAKEVEN_SLIPPAGE_BPS / 1e4
    )
    best = max(b.high for b in held) if side > 0 else min(b.low for b in held)
    if not side * (best - cost_line) > 0:
        return None, "never above the cost line (a failure, not a give-back)"
    q = quotes(sym, day, five_sec_dir)
    out = {"day": day, "symbol": sym, "side": trade["side"], "exit": trade["exit_time"][:8],
           "reason": trade["reason"], "mfe_r": trade.get("mfe_r")}
    for h in HORIZONS:
        m = mid_at(q, _secs(trade["exit_time"]) + 60 * h)
        if m is None:
            return None, f"no quote at exit + {h} min"
        out[f"bp{h}"] = side * (m - exit_px) / exit_px * 1e4
    return out, ""


def measure(logs_dir: str, five_sec_dir: str, minute_dir: str) -> dict:
    scored, skipped = [], {}
    for t in candidates(logs_dir):
        if len(scored) == N:
            break
        r, why = score(t, five_sec_dir, minute_dir)
        if r:
            scored.append(r)
        else:
            skipped[why] = skipped.get(why, 0) + 1
    res = {"n": len(scored), "skipped": skipped, "trades": scored}
    for h in HORIZONS:
        xs = [x[f"bp{h}"] for x in scored]
        mean = st.mean(xs) if xs else float("nan")
        sd = st.stdev(xs) if len(xs) > 1 else 0.0
        res[f"mean{h}"], res[f"median{h}"] = mean, (st.median(xs) if xs else float("nan"))
        res[f"t{h}"] = mean / (sd / math.sqrt(len(xs))) if sd > 0 else 0.0
        res[f"up{h}"] = sum(x > 0 for x in xs) / len(xs) if xs else float("nan")
    return res


def verdict(r: dict) -> str:
    if r["n"] < N:
        return "WAIT"
    return "PASS" if r["mean15"] > HURDLE_BP and r["t15"] >= MIN_T else "FAIL"


def show(r: dict) -> None:
    print(f"scored {r['n']} (need {N}); not scored: {r['skipped'] or 'none'}")
    for h in HORIZONS:
        tag = "judged" if h == 15 else "reported"
        print(f"  +{h:2d} min ({tag}): mean {r[f'mean{h}']:+7.1f} bp t {r[f't{h}']:+5.2f}"
              f" median {r[f'median{h}']:+7.1f} recovered {r[f'up{h}']:.0%}")


# --- known-answer test ---


def _write_day(base: str, day: str, sym: str, rows_t: list, rows_q: list) -> None:
    cols = ["date", "open", "high", "low", "close", "volume"]
    for name, rows in (("trades", rows_t), ("bid_ask", rows_q)):  # Parquet, as the real data
        path = os.path.join(base, day, f"{sym}_{name}.csv")
        columnar.write_rows(path, cols, (dict(zip(cols, r, strict=True)) for r in rows))


def dry() -> None:
    """Synthetic: a $50 name quoted 49.99 / 50.01. Long entry 10:00:00 @ 50.00, 20 shares; it runs to 50.50
    (past the cost line: 2 x $1 / 20 = 0.10 + 0.01 half spread + 0.01 = 50.12), the trail sells @ 49.95 at
    10:05:00, and the mid is 50.30 from 10:08:00 on: +5 min (10:10) = +15 min (10:20) = (50.30 - 49.95) /
    49.95 = +70.07 bp. Same thing for a short mirrored. Plus trades that must not count: a winner, a
    failure (never above the cost line), a time-stop exit, one before FIRST_DAY, one exiting after 15:40."""
    tmp = tempfile.mkdtemp(prefix="giveback_dry_")
    logs, five, minute = (os.path.join(tmp, x) for x in ("logs", "5s", "1m"))
    os.makedirs(logs)

    def path(day, sym, lo_px, hi_px, mid_after, start=36000, end=37800, after=36480):
        rt, rq = [], []
        for s in range(start, end, 5):
            ts = f"{day} {_hms(s)}"
            mid = mid_after if s >= after else 50.0
            hi = hi_px if 36060 <= s < 36300 else 50.01
            lo = lo_px if 36060 <= s < 36300 else 49.99
            rt.append([ts, mid, hi, lo, mid, 100])
            rq.append([ts, mid - 0.01, max(hi, mid + 0.01) + 0.01, min(lo, mid - 0.01) - 0.01, mid + 0.01, 0])
        return rt, rq

    trades = []
    base = {"entry_time": "10:00:00", "exit_time": "10:05:00", "shares": "20", "entry_price": "50.0",
            "stop_pct": "1.0", "risk_usd": "10", "commission": "2", "r_multiple": "-0.2", "mfe_r": "1.0"}
    # long give-back: runs to 50.50, out @ 49.95, then mid 50.30
    _write_day(five, "2026-12-07", "AAA", *path("2026-12-07", "AAA", 49.99, 50.50, 50.30))
    trades.append({**base, "date": "2026-12-07", "symbol": "AAA", "side": "long", "reason": "trail",
                   "exit_price": "49.95", "net_pnl": "-3.0"})
    # short give-back: runs to 49.50, out @ 50.05, then mid 49.70 -> (50.05 - 49.70) / 50.05 = +69.93 bp
    _write_day(five, "2026-12-08", "BBB", *path("2026-12-08", "BBB", 49.50, 50.01, 49.70))
    trades.append({**base, "date": "2026-12-08", "symbol": "BBB", "side": "short", "reason": "breakeven-stop",
                   "exit_price": "50.05", "net_pnl": "-3.0"})
    # a failure: never past the cost line (best 50.05 < 50.12)
    _write_day(five, "2026-12-08", "CCC", *path("2026-12-08", "CCC", 49.99, 50.05, 50.30))
    trades.append({**base, "date": "2026-12-08", "symbol": "CCC", "side": "long", "reason": "stop",
                   "exit_price": "49.95", "net_pnl": "-3.0"})
    # filtered before prices: a winner, a time stop, too early a day, an exit after 15:40
    for extra in ({"symbol": "DDD", "net_pnl": "4.0"}, {"symbol": "EEE", "reason": "time-stop"},
                  {"symbol": "FFF", "date": "2026-12-04"}, {"symbol": "GGG", "exit_time": "15:41:00"}):
        trades.append({**base, "date": "2026-12-08", "side": "long", "reason": "trail", "exit_price": "49.95",
                       "net_pnl": "-3.0", **extra})
    cols = list(trades[0].keys())
    with open(os.path.join(logs, "top_trade_rate_journal.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(trades)

    assert [t["symbol"] for t in candidates(logs)] == ["AAA", "BBB", "CCC"], candidates(logs)
    r = measure(logs, five, minute)
    assert r["n"] == 2, r
    assert r["skipped"] == {"never above the cost line (a failure, not a give-back)": 1}, r["skipped"]
    a, b = (50.30 - 49.95) / 49.95 * 1e4, (50.05 - 49.70) / 50.05 * 1e4
    for h in HORIZONS:
        got = sorted(x[f"bp{h}"] for x in r["trades"])
        assert all(abs(g - e) < 1e-6 for g, e in zip(got, sorted([a, b]), strict=True)), (h, got)
    assert verdict(r) == "WAIT"  # 2 < 40
    # the rule itself: 40 trades at +70 bp +- noise pass; at +20 bp they fail; at -70 they fail
    for level, want in ((70.0, "PASS"), (20.0, "FAIL"), (-70.0, "FAIL")):
        xs = [level + (5 if i % 2 else -5) for i in range(N)]
        fake = {"n": N, "mean15": st.mean(xs), "t15": st.mean(xs) / (st.stdev(xs) / math.sqrt(N))}
        assert verdict(fake) == want, (level, verdict(fake))
    print("dry: all known answers OK")


def main() -> None:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry", action="store_true")
    g.add_argument("--peek", action="store_true")
    g.add_argument("--judge", action="store_true")
    a = ap.parse_args()
    if a.dry:
        dry()
        return
    if a.peek:  # journal fields only: no bar or quote is read
        c = candidates(exits.LOGS_DIR)
        days = sorted({t["date"] for t in c})
        print(f"{len(c)} candidate trades (losers closed by a stop / trail, before the cost-line check)"
              f" on {len(days)} day(s); the judge needs {N} scored give-backs")
        return
    os.makedirs(OUT, exist_ok=True)
    done = os.path.join(OUT, "judge_done.json")
    if os.path.exists(done):
        sys.exit(f"the judge already ran: {done}")
    r = measure(exits.LOGS_DIR, exits.FIVE_SEC_DIR, exits.MINUTE_DIR)
    v = verdict(r)
    if v == "WAIT":  # no move is shown before the 40th trade: a partial look would be a second judge
        print(f"scored {r['n']} of {N} give-backs (not scored: {r['skipped'] or 'none'}): no verdict yet,"
              " nothing recorded; fetch the newer days' bars and run again")
        return
    show(r)
    print("VERDICT:", v)
    with open(done, "w") as f:
        json.dump({"verdict": v, "result": r}, f, default=str)


if __name__ == "__main__":
    main()
