"""Judge the ttr turn warm-up A/B (PR #161) ONCE, after 10 RTH days from 2026-11-30 (judge after 12-11).
Rule pre-registered in the research log 2026-11-27 (written before any judge day). Usage (any cwd, run with -I):
  warmup_ab_judge.py D1,...,D10 [--dry]      --dry reads a built-in synthetic set: a code check, NOT a judgement.
Data: algo/logs/top_trade_rate_turns.csv (ts, symbol, arm, event turn|signal|blocked) + top_trade_rate_journal.csv.
Unit = a turn that had a signal: arm A = a 'signal' event in the turn; arm W = a 'signal' or 'blocked' event. Outcome =
the net $/risk (R) of the trade opened in that turn (journal entry within TURN+60 s of the turn's start, same symbol),
0 R when the turn's signal(s) led to no trade (W-blocked and gone, a refused entry): skipped signals COUNT, as zeros.
PASS (W adopted as default; else A stays) = ALL of: >= 30 signal-turns per arm; mean R per signal-turn W > A overall;
W > A in each half (days 1-5, 6-10); W > A after dropping each arm's single best trade; no |R| > 20 rows.
The CI of the difference (bootstrap, 2000) is printed, not gating."""
import csv, os, random, statistics as st, sys
from datetime import datetime, timedelta
LOGS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "backend", "algo", "logs")  # read only
TURN_S, SLACK_S, MIN_N = 180, 60, 30
args = [a for a in sys.argv[1:] if not a.startswith("--")]; dry = "--dry" in sys.argv
days = args[0].split(",") if args else []

def load(dry):
    if dry:
        rng = random.Random(1); turns, journal = [], []
        for d in range(10):
            day = f"2026-12-{1 + d:02d}"
            for i in range(14):
                arm = rng.choice("AW"); t = datetime.fromisoformat(f"{day}T10:{i:02d}:00-05:00")
                sym = f"S{i}"
                turns += [dict(ts=t.isoformat(), symbol=sym, arm=arm, event="turn"),
                          dict(ts=(t + timedelta(seconds=30)).isoformat(), symbol=sym, arm=arm,
                               event="blocked" if arm == "W" else "signal")]
                if arm == "A" or rng.random() < .6:
                    journal.append(dict(date=day, symbol=sym, entry_time=(t + timedelta(seconds=40)).strftime("%H:%M:%S"),
                                        net_pnl=str(rng.gauss(-1, 8)), risk_usd="12"))
                days_ = days or [f"2026-12-{1 + k:02d}" for k in range(10)]
        return turns, journal, [f"2026-12-{1 + k:02d}" for k in range(10)]
    r = lambda n: list(csv.DictReader(open(os.path.join(LOGS, n))))
    return r("top_trade_rate_turns.csv"), r("top_trade_rate_journal.csv"), days

turns, journal, days = load(dry)
print(("DRY RUN (code check, NOT a judgement): " if dry else "JUDGE: ") + ",".join(days))
assert len(days) == 10, "the rule is for exactly 10 RTH days"
def when(date, hms): return datetime.fromisoformat(f"{date}T{hms}")
units = {}   # (symbol, turn start) -> dict
rows = sorted(turns, key=lambda r: r["ts"])
for r in rows:
    t = datetime.fromisoformat(r["ts"]); day = t.strftime("%Y-%m-%d")
    if day in days and r["event"] == "turn":
        units[(r["symbol"], t)] = dict(arm=r["arm"], day=day, sig=False, pnl=0.0, trade=False)
for r in rows:   # a signal belongs to the symbol's latest turn that started before it
    t = datetime.fromisoformat(r["ts"])
    if r["event"] not in ("signal", "blocked"): continue
    cands = [k for k in units if k[0] == r["symbol"] and k[1] <= t]
    if cands: units[max(cands, key=lambda k: k[1])]["sig"] = True
bad = 0
for j in journal:
    if j["date"] not in days or not j.get("entry_time"): continue
    e = when(j["date"], j["entry_time"]).replace(tzinfo=None)
    cands = [(k, u) for k, u in units.items() if k[0] == j["symbol"] and k[1].replace(tzinfo=None) <= e
             <= k[1].replace(tzinfo=None) + timedelta(seconds=TURN_S + SLACK_S)]
    if not cands: continue
    k, u = max(cands, key=lambda c: c[0][1])
    risk = float(j["risk_usd"] or 0) or 1.0; r_ = float(j["net_pnl"]) / risk
    if abs(r_) > 20: bad += 1; continue
    u["pnl"] += r_; u["trade"] = True
S = {a: [u for u in units.values() if u["arm"] == a and u["sig"]] for a in "AW"}
def mean(xs): return sum(xs) / len(xs) if xs else float("nan")
def rs(us, drop_best=False):
    x = sorted(u["pnl"] for u in us)
    return x[:-1] if drop_best and x else x
print(f"signal-turns A {len(S['A'])}  W {len(S['W'])}; trades A {sum(u['trade'] for u in S['A'])} W {sum(u['trade'] for u in S['W'])}; |R|>20 dropped {bad}")
diff = lambda a, w: mean(rs(w)) - mean(rs(a))
overall = diff(S["A"], S["W"])
halves = [diff([u for u in S["A"] if u["day"] in days[i:i + 5]], [u for u in S["W"] if u["day"] in days[i:i + 5]]) for i in (0, 5)]
nob = mean(rs(S["W"], True)) - mean(rs(S["A"], True))
rng = random.Random(7); bs = []
for _ in range(2000):
    a = [rng.choice(S["A"])["pnl"] for _ in S["A"]] if S["A"] else [0]; w = [rng.choice(S["W"])["pnl"] for _ in S["W"]] if S["W"] else [0]
    bs.append(mean(w) - mean(a))
bs.sort()
print(f"mean R per signal-turn: A {mean(rs(S['A'])):+.3f}  W {mean(rs(S['W'])):+.3f}  diff {overall:+.3f}  (CI95 {bs[50]:+.3f}..{bs[1949]:+.3f})")
print(f"halves diff {halves[0]:+.3f} / {halves[1]:+.3f};  without each arm's best trade {nob:+.3f}")
ok = (min(len(S["A"]), len(S["W"])) >= MIN_N, overall > 0, all(h > 0 for h in halves), nob > 0, bad == 0)
print("checks (n>=30, overall, both halves, no-best, no bad rows):", ok)
print("RESULT:", ("PASS (adopt W as the default)" if all(ok) else "FAIL (keep A; remove the A/B code)") + (" [dry]" if dry else ""))
