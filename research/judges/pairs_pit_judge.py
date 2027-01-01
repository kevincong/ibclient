#!/usr/bin/env python3
"""H-PAIRS3: does the VIX rule of R119 also help on stocks nobody picked with hindsight?

Written 2026-12-28, before any result on this data. R119 (pairs_judge.py) found that pairs_stat_arb's residual book does
better when it opens only after a VIX close of 20 or more, but on 61 large stocks chosen in 2026, i.e. survivors. This
asks the same of the S&P 500 as it was, and leaves those 61 out, so no price series here helped to choose the rule.

DATA   backend/backtest/data: sp500px (daily adjusted bars of the members IB can price), sp500/components.csv (who was a
       member when), sector_adj (XLB XLE XLF XLI XLK XLP XLU XLV XLY), vix.
UNIVERSE  on the first session of each quarter, the 100 members with the highest median dollar volume over the last 60
       sessions that aren't among R119's 61. A stock's ETF is the sector ETF its last 250 daily returns correlate with
       most (nothing in the data says the sector of that day); it keeps it while a position is open. A stock that leaves
       the list opens nothing new; one whose bars end is closed at its last price, and counted.
RULES  the shipped residual book as in pairs_judge.py, with and without the VIX rule. $2,000 a stock, the same costs. A bar that jumps by half or more and is undone the next day is a bad print: left out.
DAYS   2008-01-01 to the last bar, read once: nothing is chosen on this data.
PASS   all of: the book with the VIX rule nets > 0 and more than the book without it (Tiered); > 0 with costs x 1.5; > 0
       without its best year; and its gross result per dollar traded is higher. One variant. PASS keeps the rule and says
       it isn't only hindsight in the stock list; FAIL means the book has no case left: retire it.
WHAT IT CAN'T SHOW  IB has no history for most delisted names, so failed companies are missing here too: the share of the
       index with a bar is printed. The market's own years are those of R119, so this is a test of the stocks, not of time.

CORRECTED after R120's run (2026-12-28, R129). R120 took share counts, fees and spreads from the store's adjusted prices,
and this docstring said that overstates the fees "a little". It doesn't: a price adjusted for later splits is tiny in old
years (NVDA about $0.50 in 2008, traded at about $20), so half a cent a share and the fees per share came to about $47 on
a $2,000 order instead of about $1. Both books paid it. Prices are now multiplied by the splits that came later
(pairs_pit_splits.json, from Yahoo on 2026-12-28); dividends stay in, so old fees are still slightly high. Nothing else
changed, and R120 keeps its verdict: `--adjusted-fees` repeats it. A run of the corrected script on the IB data is a new
test of days already read, with its own registry row.

Usage (from the repo root, project venv): python research/judges/pairs_pit_judge.py [DATA] [--adjusted-fees]
"""

import csv
import json
import math
import os
import sys
from bisect import bisect_right

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(os.path.dirname(os.path.dirname(HERE)), "backend"))
import pairs_judge as base  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.dirname(HERE)), "backend", "backtest", "data")
SPLITS = os.path.join(HERE, "pairs_pit_splits.json")  # {symbol: [[ex-date, new shares per old], ...]}
ETFS = ["XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY"]
START = "2008-01-01"
SIZE, VOLUME_DAYS, CORR_DAYS = 100, 60, 250


def rows(path: str):
    """The rows of a data file: the store's Parquet, or a plain CSV (the test's)."""
    if os.path.exists(path):
        with open(path, newline="") as f:
            return list(csv.DictReader(f))
    from backtest import columnar

    return list(columnar.dict_rows(path))


def names(folder: str) -> list[str]:
    return sorted({f.rsplit(".", 1)[0] for f in os.listdir(folder) if f.endswith((".csv", ".parquet"))})


class Market:
    """What pairs_judge.Ledger needs (close, last, raw) plus dollar volumes and membership."""

    def __init__(self, data: str, adjusted_fees: bool = False) -> None:
        bars = {e: rows(os.path.join(data, "sector_adj", "1day", f"{e}.csv")) for e in ETFS}
        self.days = sorted({r["date"][:10] for r in bars["XLF"]})
        at = {d: i for i, d in enumerate(self.days)}
        members = rows(os.path.join(data, "sp500", "components.csv"))
        self._from = [r["date"][:10] for r in members]
        self._who = [{t.strip().upper().replace(".", " ") for t in r["tickers"].split(",")} for r in members]
        order = np.argsort(self._from)
        self._from, self._who = [self._from[i] for i in order], [self._who[i] for i in order]
        ever = set().union(*self._who)
        folder = os.path.join(data, "sp500px", "1day")
        for sym in names(folder):
            if sym in ever and sym not in ETFS:
                bars[sym] = rows(os.path.join(folder, f"{sym}.csv"))
        from backtest.bars import repair  # the splits IB's bars get wrong

        self.close, self.last, self.volume, self.final, self.dropped = {}, {}, {}, {}, 0
        for sym, got in bars.items():
            c, v = np.full(len(self.days), math.nan), np.zeros(len(self.days))
            for r in got:
                i = at.get(r["date"][:10])
                if i is not None and float(r["close"]) > 0:
                    c[i], v[i] = float(r["close"]), float(r["close"]) * float(r["volume"] or 0)
            have = np.flatnonzero(~np.isnan(c))
            k, factor = repair(sym, [self.days[i] for i in have], c[have])
            c[have[:k]] *= factor  # dollar volume is unchanged by a split
            for i in range(1, len(c) - 1):
                jump = c[i] / c[i - 1]
                if (jump < 0.67 or jump > 1.5) and 0.85 <= c[i + 1] / c[i - 1] <= 1.18:
                    c[i], self.dropped = math.nan, self.dropped + 1
            seen = np.where(np.isnan(c), 0, np.arange(len(c)))
            self.close[sym], self.volume[sym] = c, v
            self.last[sym] = c[np.maximum.accumulate(seen)]
            self.final[sym] = int(seen.max())
        self.raw = self.last if adjusted_fees else self._traded()
        self.ret = {}
        for s, c in self.close.items():
            self.ret[s] = np.full(len(c), math.nan)
            self.ret[s][1:] = np.log(c[1:] / c[:-1])
        vix = {r["date"][:10]: float(r["close"]) for r in rows(os.path.join(data, "vix", "1day", "VIX.csv"))}
        self.vix = [vix.get(d, math.nan) for d in self.days]
        for i in range(1, len(self.vix)):
            if math.isnan(self.vix[i]):
                self.vix[i] = self.vix[i - 1]

    def _traded(self) -> dict[str, np.ndarray]:
        """The closes without the splits that came later: about what a share cost that day."""
        with open(SPLITS) as f:
            splits = json.load(f)
        days, out = np.array(self.days), {}
        for sym, closes in self.last.items():
            factor = np.ones(len(days))
            for day, ratio in splits.get(sym, []):
                factor[days < day] *= ratio
            out[sym] = closes * factor
        return out

    def members(self, i: int) -> set[str]:
        k = bisect_right(self._from, self.days[i]) - 1
        return self._who[k] if k >= 0 else set()

    def universe(self, i: int) -> tuple[dict[str, str], float]:
        """{stock: its ETF} chosen on session ``i`` from bars up to it, and the share of the index with a bar."""
        index = self.members(i)
        priced = [s for s in index if s in self.close and not math.isnan(self.close[s][i])]
        etf = np.array([self.ret[e][i - CORR_DAYS + 1 : i + 1] for e in ETFS])
        volume = {s: float(np.median(self.volume[s][i - VOLUME_DAYS + 1 : i + 1])) for s in priced}
        out: dict[str, str] = {}
        for s in sorted(volume, key=volume.get, reverse=True):
            r = self.ret[s][i - CORR_DAYS + 1 : i + 1]
            if s in base.STOCK_ETF or np.isnan(r).any() or r.std() == 0:
                continue
            out[s] = ETFS[int(np.argmax([np.corrcoef(r, e)[0, 1] for e in etf]))]
            if len(out) == SIZE:
                break
        return out, len(priced) / len(index) if index else 0.0


def book(m: Market, days: range, lists: dict[int, dict[str, str]], least_vix: float, plan="tiered", cost_x=1.0, fits=None):
    """The residual book on lists that change each quarter. ``least_vix`` 0 = opens every day."""
    fits = {} if fits is None else fits
    led, trades = base.Ledger(m, plan, cost_x), []
    side: dict[str, int] = {}
    etf_of: dict[str, str] = {}
    beta: dict[str, float] = {}
    opened: dict[str, int] = {}
    ended = 0
    now: dict[str, str] = {}
    for i in days:
        now = lists.get(i, now)
        led.mark(i)
        may_open = m.vix[i - 1] >= least_vix
        for s in sorted({*now, *side}):
            held = side.get(s, 0)
            if held and i > m.final[s]:  # no bars any more
                want, ended = 0, ended + 1
            elif math.isnan(m.close[s][i]) or not (held or may_open):
                continue
            else:
                etf = etf_of[s] if held else now[s]
                key = (s, etf, i)
                if key not in fits:
                    a, b = (m.ret[x][i - base.WINDOW + 1 : i + 1] for x in (s, etf))
                    fits[key] = None if np.isnan(a).any() or np.isnan(b).any() else (base.fit(a, b) or (None, 1.0))[:2]
                if fits[key] is None:
                    continue  # too little history: the stock stays as it is
                score, slope = fits[key]
                fresh = 0
                if score is not None:
                    beta[s] = slope
                    if may_open and s in now and abs(score) > 1.5:
                        fresh = 1 if score < 0 else -1
                keep = score is not None and ((held > 0 and score <= -0.5) or (held < 0 and score >= 0.75))
                want = held if keep else fresh
            if want == held:
                continue
            if held:
                led.trade(i, s, s, -led.pos.get((s, s), 0.0))
                trades.append((m.days[opened[s]], m.days[i], s, held))
                del side[s]
            if want:
                dollars = base.whole(base.LEG_B, m.raw[s][i])
                if dollars > 0:
                    if not held:
                        etf_of[s] = now[s]
                    led.trade(i, s, s, want * dollars)
                    side[s], opened[s] = want, i
        for etf in ETFS:
            price = m.raw[etf][i]
            want = {s: -beta.get(s, 1.0) * led.pos.get((s, s), 0.0) for s in side if etf_of[s] == etf}
            have = sum(v for (g, x), v in led.pos.items() if x == etf)
            target = round(sum(want.values()) / price) * price
            if abs(target - have) < price / 2 or (
                target and abs(have) > price / 2 and abs(target - have) < max(price, 0.05 * abs(target))
            ):
                continue
            led.trade(i, "hedge", etf, target - have)
    return led, trades, ended


def judge(data: str, start: str = START, adjusted_fees: bool = False) -> dict:
    m = Market(data, adjusted_fees)
    first = next(i for i, d in enumerate(m.days) if d >= start)
    if first <= CORR_DAYS:
        raise SystemExit(f"NOT READY: {m.days[0]} is too late for {CORR_DAYS} sessions before {start}")
    days = range(first, len(m.days))
    lists, seen = {}, []
    for i in days:
        a, b = m.days[i - 1], m.days[i]
        if i == first or (a[:4], (int(a[5:7]) - 1) // 3) != (b[:4], (int(b[5:7]) - 1) // 3):
            lists[i], share = m.universe(i)
            seen.append(share)
    print(f"{m.days[first]}..{m.days[-1]}: {len(set().union(*lists.values()))} stocks in {len(lists)} quarterly lists; "
          f"the index's share with a bar: {min(seen):.0%} at worst, {np.median(seen):.0%} median; bad prints left out: {m.dropped}")  # fmt: skip
    fits: dict = {}
    out = {}
    for name, least in (("every day", 0.0), ("VIX >= 20", 20.0)):
        for plan in ("tiered", "fixed"):
            led, trades, ended = book(m, days, lists, least, plan, fits=fits)
            out[name, plan] = r = base.summary(m, led, trades, days)
            print(base.line(name, r), f"({plan}; {ended} positions ended with their bars)")
        print("   by year (fixed):", " ".join(f"{y} {v:+.0f}" for y, v in r["years"].items()))
    gated, plain = out["VIX >= 20", "tiered"], out["every day", "tiered"]
    dear = base.summary(m, *book(m, days, lists, 20.0, "tiered", 1.5, fits)[:2], days)["net"]
    checks = {
        "net > 0": gated["net"] > 0,
        "more than every day": gated["net"] > plain["net"],
        "costs x 1.5": dear > 0,
        "without best year": gated["net"] - gated["best_year"] > 0,
        "gross per $ higher": gated["bp"] > plain["bp"],
    }
    print(", ".join(f"{k}: {'yes' if v else 'NO'}" for k, v in checks.items()))
    print("PASS" if all(checks.values()) else "FAIL", f"(t {gated['t']:.2f})")
    return {"checks": checks, "out": out}


if __name__ == "__main__":
    given = [a for a in sys.argv[1:] if a != "--adjusted-fees"]
    judge(given[0] if given else DATA, adjusted_fees="--adjusted-fees" in sys.argv)
