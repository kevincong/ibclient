"""R116 H-FTREND: long/short daily trend on eight futures markets, as registered 2026-12-27.

    python research/judges/futures_trend.py screen   # data only: coverage, bad prints, vendor vs IB
    python research/judges/futures_trend.py once     # the one judge run (2026-12-28: FAIL)

Needs the bought history (backend/backtest/sources/futures_vendor.py, not in the repo: licensed to its buyer) and,
for `screen`, IB's contract bars (`python -m backtest fetch --futures ...`). BACKTEST_DATA = the data folder.

RULE, written before any bar was downloaded.
Markets (micro traded <- full-size proxy, dollars per proxy point): MES <- ES 5, M2K <- RTY 5, 10Y <- ZN 150
(about $10 a basis point; long ZN = long the note), MGC <- GC 10, SIL <- SI 1,000, MCL <- CL 100,
M6E <- 6E 12,500, M6A <- 6A 10,000. Daily bars and settlements 2010-06-06..2026-12-24; signals and marks on
settlements. The contract held follows the micro's roll rule (ZN: quarterly, 5 business days before first
notice), difference back-adjusted. RTY enters when its CME history allows (2017-07).
Signal: z_L = (P_t - P_t-L) / (sigma sqrt(L)) for L = 63, 126, 252; the mean of clip(z_L, -2, 2) / 2; sigma =
sd of the last 60 daily point changes. A market trades once it has 252 sessions.
Size: contracts = signal x C x 0.10 x 1.5 / (8 x M x sigma x sqrt(252)), C = $170,000, the diversification
multiplier 1.5 fixed (no tune half to fit it on). Book volatility over 15% scales all positions down. A
position changes only when the unrounded target is 0.75 contract or more from what is held.
Fills: decided on day t's settlement, filled at the next weekday bar's open plus one micro tick against,
$1 a contract a side; a roll is two trades.
PASS, all of: (1) Newey-West (5 lags) t of the mean daily P&L >= 2.13 (3 variants); (2) net > 0 in each half
of the days; (3) net > 0 at twice the costs. One run.
Told, not deciding: moving-average crossovers, the sign of the three moves, by year, by market.

As run, `sign only` crashed after the verdict was printed (no guard on the first days) and was run apart;
this copy has the guard and relative paths, nothing else changed.
"""

import glob
import hashlib
import os
import statistics as st
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)

from backtest.daily import futures_sim as sim  # noqa: E402
from backtest.sources import futures_data as fd  # noqa: E402
from backtest.sources import futures_vendor as fv  # noqa: E402

from app.core.market import futures as fut  # noqa: E402

DATA_ROOT = os.environ.get("BACKTEST_DATA") or os.path.join(BACKEND, "backtest", "data")
DATA = os.path.join(DATA_ROOT, "futures")
VENDOR = os.path.join(DATA_ROOT, os.path.relpath(fv.VENDOR_DIR, os.path.join("backtest", "data")))
CAPITAL = 170_000.0
# micro traded <- proxy, dollars per proxy point, one micro tick in dollars
MARKETS = [
    ("MES", "ES", 5.0, 1.25),
    ("M2K", "RTY", 5.0, 0.5),
    ("10Y", "ZN", 150.0, 1.0),
    ("MGC", "GC", 10.0, 1.0),
    ("SIL", "SI", 1000.0, 5.0),
    ("MCL", "CL", 100.0, 1.0),
    ("M6E", "6E", 12500.0, 1.25),
    ("M6A", "6A", 10000.0, 1.0),
]


def proxy(root, symbol):
    """The full-size contract with the micro's roll rule; the 10-year note rolls before first notice."""
    m = fut.MARKETS[root]
    months, days, anchor = m.months, m.roll_days, m.roll_anchor
    if symbol == "ZN":
        months, days, anchor = fut.QUARTERLY, 5, "notice"
    return fut.Market(root, symbol, "", symbol, m.sector, m.delivery, months, days, anchor, symbol, True)


def clip2(x):
    return max(-2.0, min(2.0, x))


def sd60(p):
    d = [b - a for a, b in zip(p[-61:], p[-60:], strict=False)]
    return st.stdev(d)


def main_rule(p):
    s = sd60(p)
    return sum(clip2((p[-1] - p[-1 - n]) / (s * n**0.5)) / 2 for n in (63, 126, 252) if len(p) > n) / 3


def crossovers(p):
    s, out = sd60(p), 0.0
    for fast, slow in ((16, 64), (32, 128), (64, 256)):
        n = min(slow, len(p))
        out += clip2((sum(p[-fast:]) / fast - sum(p[-n:]) / n) / (s * (slow / 3) ** 0.5)) / 2
    return out / 3


def sign_only(p):
    return sum((p[-1] > p[-1 - n]) - (p[-1] < p[-1 - n]) for n in (63, 126, 252) if len(p) > n) / 3


def load():
    built = fv.series([proxy(r, s) for r, s, _, _ in MARKETS], VENDOR)
    traded = [sim.Traded(r, m, t) for r, _, m, t in MARKETS]
    series = {r: built[r][0].rows for r, *_ in MARKETS}
    bars = {r: built[r][1] for r, *_ in MARKETS}
    return built, traded, series, bars


def screen():
    built, *_ = load()
    for root, symbol, *_ in MARKETS:
        out, bars, unsettled = built[root]
        rows = out.rows
        print(
            f"{root:4}<-{symbol:3} {len(rows)} days {rows[0]['date']}..{rows[-1]['date']}, {len(out.rolls)} rolls "
            f"({sum(r['bridged'] is None for r in out.rolls)} unbridged), {len(out.missing)} business days "
            f"missing, {unsettled} bar days without settlement (all contracts)"
        )
        # daily moves far outside their own volatility
        p = [r["adj_close"] for r in rows]
        big = []
        for i in range(61, len(p)):
            s = sd60(p[:i])
            if s and abs(p[i] - p[i - 1]) > 8 * s:
                big.append((rows[i]["date"], rows[i]["contract"], round((p[i] - p[i - 1]) / s, 1), rows[i]["close"]))
        print("     moves over 8 sd:", big)
        # the same contract month at IB (micro): settlement vs its daily close
        diffs, _unit = [], None
        for c in fd.load_contracts(DATA, root):
            key = f"{c.expiry.year}:{symbol}{c.local_symbol[-2:]}"
            ib = fd.load_bars(DATA, root, c.local_symbol)
            for day, b in bars.get(key, {}).items():
                if day in ib and day < "2026-12-25" and b["close"]:
                    if root == "10Y":
                        continue  # a yield, not the note's price
                    diffs.append(abs(ib[day]["close"] / b["close"] - 1))
        if diffs:
            diffs.sort()
            print(
                f"     vs IB same month: {len(diffs)} contract-days, median {diffs[len(diffs) // 2]:.5%}, "
                f"95th {diffs[int(len(diffs) * 0.95)]:.4%}, max {diffs[-1]:.3%}"
            )


def stats(res, label):
    x = res.pnl
    half = len(x) // 2
    mean = sum(x) / len(x)
    t = sim.newey_west_t(x)
    sharpe = mean / st.stdev(x) * 252**0.5
    eq, peak, dd = 0.0, 0.0, 0.0
    for v in x:
        eq += v
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    print(
        f"{label}: {len(x)} days {res.days[0]}..{res.days[-1]} | net ${sum(x):+,.0f} (${mean:+.2f}/day, "
        f"{mean * 252 / CAPITAL:+.2%}/yr) t {t:+.2f} Sharpe {sharpe:+.2f} | halves ${sum(x[:half]):+,.0f} / "
        f"${sum(x[half:]):+,.0f} | vol {st.stdev(x) * 252**0.5 / CAPITAL:.1%} | worst fall ${dd:,.0f} | "
        f"costs ${res.costs:,.0f}, {res.trades} contracts traded"
    )
    return t, sum(x[:half]), sum(x[half:]), sum(x)


def once():
    paths = [__file__, *(f"{BACKEND}/backtest/{n}.py" for n in ("futures_vendor", "futures_sim", "futures_data"))]
    paths += [f"{BACKEND}/app/core/market/futures.py", *sorted(filter(os.path.isfile, glob.glob(f"{VENDOR}/*")))]
    for p in paths:
        h = hashlib.sha256()
        with open(p, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
        print(h.hexdigest()[:16], os.path.basename(p))
    _, traded, series, bars = load()
    sizing = sim.Sizing(capital=CAPITAL, n=8, idm=1.5)
    main = sim.simulate(traded, series, bars, main_rule, sizing)
    t, h1, h2, _ = stats(main, "MAIN")
    double = sim.simulate(traded, series, bars, main_rule, sizing, cost_scale=2.0)
    *_, net2 = stats(double, "MAIN, costs x2")
    conds = [(f"t {t:.2f} >= 2.13", t >= 2.13), ("net > 0 in both halves", h1 > 0 and h2 > 0), ("net > 0 at 2x costs", net2 > 0)]
    for name, ok in conds:
        print(("ok    " if ok else "FAIL  ") + name)
    print("VERDICT:", "PASS" if all(ok for _, ok in conds) else "FAIL")
    print("\n-- told, not deciding")
    stats(sim.simulate(traded, series, bars, crossovers, sizing), "crossovers")
    stats(sim.simulate(traded, series, bars, sign_only, sizing), "sign only")
    by_year = {}
    for d, v in zip(main.days, main.pnl, strict=False):
        by_year[d[:4]] = by_year.get(d[:4], 0) + v
    print("by year:", {k: round(v) for k, v in by_year.items()})
    print("by market:", {k: round(v) for k, v in main.by_market.items()})
    print("days held:", main.held)


if __name__ == "__main__":
    {"screen": screen, "once": once}[sys.argv[1]]()
