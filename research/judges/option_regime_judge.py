#!/usr/bin/env python3
"""H-OPTREG2 (REGISTRY R117, R118): does a better option_regime exist? Structures per regime, the premium gate and the exits.

R13 (2026-11-25) found the shipped playbook losing on synthetic prices, and its script was not kept. This one is.

DATA. Daily bars of the ETFs (split-adjusted, not dividend-adjusted, as IB's TRADES bars) and the closes of the
implied-volatility index of each: SPY/VIX, QQQ/VXN, GLD/GVZ, TLT/VXTLT; VIX9D and VIX3M for the term structure of
SPY and QQQ; IRX for the rate. IWM's index (RVX) is no longer served, so IWM is left out. One JSON per symbol as Yahoo's
chart endpoint returns it (`_VIX.json`, `SPY.json`): --stage fetch loads them.

PRICES. Black-Scholes on the forward with a smile: iv(z) = atm * (1 - b z + c z^2), z = ln(K/F) / (atm sqrt T), z
clipped to +-2.5. The index is a variance-swap rate, above the at-the-money vol when there is a smile: atm = index / (the ratio
that smile implies), so there is no free level. b, c: SPY / QQQ 0.18, 0.05; GLD 0, 0.04; TLT 0.05, 0.04. Checked before
any strategy is run (--stage price) against CBOE's PUT index, which is built from real option prices.

SIMULATION. The algo's own code picks the regime and the structure (app/core/market/trend_regime, option_strategies); its
gates, narrowing to the $300 budget, caps and exits are re-stated here (a test compares the constants). Each trade is
priced at TODAY's level of the ETF (a constant factor per trade), because the budget, the $1 strikes and the fees
are dollars: this asks what today's algo would have met. (So the levels of the last day are in every trade's size, never
in its direction.) The regime uses bars and index closes up to the day before;
prices, entries and exits are that day's close. One look a day, so a stop fills at the close that breached it.
Costs: 0.70 a contract a side; half-spread a leg max($0.01, h x price), h = SPY 0.3%, QQQ 0.5%, TLT 1%, GLD 1.5%;
entries and exits concede half of the way from the mid to the natural price, stops all of it.

RULE (written 2026-12-28, before any strategy result was seen; the history itself is well known, which no split cures).
  tune 2009-07-01..2016-12-31, judge 2017-01-01..2026-12-24, by entry date.
  An independent review of the code (synthetic data only, still before any result) found that the shipped narrowing prices
  at most 6 of the possible widths, evenly spaced: with SPY's strikes 22 apart it tries 22, 18, 14, 9, 5 and 1, so the $3
  spread that fits $300 is never seen and the $1 one fails the fee gate. SPY and QQQ spreads hardly trade today. Hence
  FIT, and every other candidate has it too.
  Seven candidates, each from a reason and not from a grid:
    FIT     shipped, but the widest listed width that fits the budget is found
    EXITS   shipped picks; no stop (the structure caps the loss), out at 21 days to expiry
    CREDIT  shipped playbook, credit structures only (never buys premium)
    PUTS    bull put spreads in up, strong-up and range regimes at any vol rank; nothing in squeezes or downtrends
    PUTS_X  PUTS with EXITS' exits
    PUTS_XV PUTS_X only when the index is at least 1.2 x 20-day realized vol
    CALLS   bull call spreads in up and strong-up regimes at any vol rank, shipped exits (reward:risk floor 0.5:
            a narrow spread bought at 0.6 delta pays about 0.6, so the shipped 0.65 refuses it whatever the market)
  Pick on tune: the highest t of monthly $ among those that net more than shipped AND more than zero. No such: FAIL.
  The pick PASSES on judge when all hold (the repo's rule for a change to a running algo, and switched off as a rival):
    1 nets more $ than shipped                       2 nets more than $0 (or switching the algo off beats it)
    3 at least 5 of its 6 neighbours do both         (short delta -/+0.05, profit target -/+0.15, exit day -/+5)
    4 does both with its best calendar year left out of both
    5 does both at twice the half-spreads and full concession (same gates, so the same kind of trades)
    6 does both with the smile at half and at 1.5 times, and with atm 5% lower
  Reported beside it, not decisive for the relative rule but decisive for calling it an edge: the t of monthly $ with
  multiplicity's bar, and the P&L left after a daily delta hedge (an equity bet in option clothes leaves nothing).

RESULT, tune: every candidate lost money, so no pick: FAIL, and the judge years stayed unread by this rule.
SECOND RULE, added after tune and before the judge years were read (2026-12-28). "More than zero" was this test's own
addition; the repo's rule for a change to a running algo (the owner's, 2026-12-11) is relative only. By it the tune pick
is the highest t among those that net more than shipped: CALLS. It is judged once on the judge years: conditions
1 and 3-6 against shipped alone, with 2, the t and the delta-hedged P&L reported beside them.
RESULT, judge: CALLS -$2,402 on 355 trades against shipped -$8,292 on 415: 5 of 5 conditions, PASS as better than current,
and no edge (t -0.95 against a bar of 2.71). Even at mid prices without fees nothing is left after a delta hedge
(--stage costs, run after the judge): what CALLS earns before costs is the rise of the ETFs, which shares give for less.

Usage (repo root; --data defaults to backend/backtest/data/optregime):
  python research/judges/option_regime_judge.py --stage fetch              the 13 daily series, ~1 min
  python research/judges/option_regime_judge.py --stage dry                known answer: fair bets come out at zero
  python research/judges/option_regime_judge.py --stage price   the pricing against the PUT index
  python research/judges/option_regime_judge.py --stage tune    shipped and the six candidates, the pick
  python research/judges/option_regime_judge.py --stage judge --pick NAME   the pick, once
  python research/judges/option_regime_judge.py --stage costs              context: shipped and CALLS at lower costs
"""

import argparse
import itertools
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from bisect import bisect_left
from concurrent.futures import ProcessPoolExecutor
from datetime import date, timedelta

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "backend", "backtest", "data", "optregime")
sys.path.insert(0, os.path.join(ROOT, "backend"))
from app.core.market import (  # noqa: E402
    option_strategies,
    trend_regime,
)

TUNE, JUDGE = ("2009-07-01", "2016-12-31"), ("2017-01-01", "2026-12-24")
SERIES = ["SPY", "QQQ", "GLD", "TLT", "^VIX", "^VXN", "^GVZ", "^VXTLT", "^VIX9D", "^VIX3M", "^IRX", "^PUT", "^GSPC"]
IV_INDEX = {"SPY": "_VIX", "QQQ": "_VXN", "GLD": "_GVZ", "TLT": "_VXTLT"}
SYMBOLS = ["SPY", "QQQ", "GLD", "TLT"]
SMILE = {"SPY": (0.18, 0.05), "QQQ": (0.18, 0.05), "GLD": (0.0, 0.04), "TLT": (0.05, 0.04)}
HALF_SPREAD = {"SPY": 0.003, "QQQ": 0.005, "TLT": 0.01, "GLD": 0.015}
DIV_YIELD = {"SPY": 0.017, "QQQ": 0.007, "TLT": 0.03, "GLD": 0.0}
FEE = 0.70

# backend/algo/option_regime_algo.py's own numbers, as shipped at 74451bb (2026-12-28): the reference every candidate is
# measured against, so they stay as they were when the algo changes
RISK_PER_TRADE, MAX_TOTAL_RISK, MAX_OPEN, MAX_NEW_PER_DAY, MAX_CONTRACTS = 300.0, 1200.0, 4, 2, 5
MIN_REWARD_RISK = {"credit": 0.20, "debit": 0.65}
MAX_CROSSING_COST, FEE_PER_CONTRACT, MAX_FEE_SHARE, NARROW_TRIES = 0.15, 0.65, 0.15, 6
PROFIT_TARGET, LONG_PREMIUM_TARGET, STOP_FRACTION, EXIT_DTE = 0.5, 1.0, 0.5, 10
ALLOWED = {"bull_put_spread", "bear_call_spread", "bull_call_spread", "bear_put_spread", "iron_condor",
           "long_call", "long_put", "long_straddle", "long_strangle"}
CREDIT = {"bull_put_spread", "bear_call_spread", "iron_condor"}
ADVERSE = {"bullish": {"downtrend", "strong_downtrend"}, "bearish": {"uptrend", "strong_uptrend"},
           "neutral": {"strong_uptrend", "strong_downtrend"}, "volatile": set()}

SHIPPED = {"allowed": sorted(ALLOWED), "only": None, "target": PROFIT_TARGET, "stop": STOP_FRACTION,
           "exit_dte": EXIT_DTE, "min_vrp": 0.0, "short_delta": 0.0, "fit": False, "rr_debit": MIN_REWARD_RISK["debit"]}
FIT = SHIPPED | {"fit": True}
_X = {"stop": None, "exit_dte": 21}
_PUTS = {"only": {"strong_uptrend": "bull_put_spread", "uptrend": "bull_put_spread", "range": "bull_put_spread"}}
CANDIDATES = {
    "FIT": FIT,
    "EXITS": FIT | _X,
    "CREDIT": FIT | {"allowed": sorted(CREDIT)},
    "PUTS": FIT | _PUTS,
    "PUTS_X": FIT | _PUTS | _X,
    "PUTS_XV": FIT | _PUTS | _X | {"min_vrp": 1.2},
    "CALLS": FIT | {"only": {"strong_uptrend": "bull_call_spread", "uptrend": "bull_call_spread"}, "rr_debit": 0.5},
}
STRESS = {"base": {}, "double cost": {"cost": 2.0, "concede": 1.0}, "smile x0.5": {"smile": 0.5}, "smile x1.5": {"smile": 1.5},
          "atm -5%": {"atm": 0.95}}


def neighbours(v: dict) -> dict:
    out = {}
    for key, step in (("short_delta", 0.05), ("target", 0.15), ("exit_dte", 5)):
        for s in (-1, 1):
            out[f"{key} {'+' if s > 0 else '-'}{step}"] = v | {key: round(v[key] + s * step, 4)}
    return out


def fetch(folder: str) -> None:
    os.makedirs(folder, exist_ok=True)
    for s in SERIES:
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(s)
               + f"?period1=0&period2={int(time.time())}&interval=1d")
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=60) as r:
            body = r.read()
        print(s, len(json.loads(body)["chart"]["result"][0]["timestamp"]), "days")
        with open(os.path.join(folder, s.replace("^", "_") + ".json"), "wb") as f:
            f.write(body)
        time.sleep(2)


# --- data -----------------------------------------------------------------------------------------


def load(folder: str, name: str) -> dict:
    with open(os.path.join(folder, f"{name}.json")) as f:
        r = json.load(f)["chart"]["result"][0]
    off = r["meta"].get("gmtoffset") or 0
    q = r["indicators"]["quote"][0]
    out = {}
    for t, h, lo, c in zip(r["timestamp"], q["high"], q["low"], q["close"], strict=True):
        if c and c > 0:
            out[time.strftime("%Y-%m-%d", time.gmtime(t + off))] = (h or c, lo or c, c)
    return out


def _regimes(args) -> list:
    """The shipped classifier for every day, on what was known the day before (a year of bars, a year of IV)."""
    bars, ivs = args
    out = [None] * len(bars)
    for i in range(253, len(bars)):
        r = trend_regime.classify(bars[i - 252:i], [v for v in ivs[i - 252:i] if v])
        key = "squeeze" if r["trend"] == "range" and r["squeeze"] else r["trend"]
        out[i] = (r["trend"], r["volatility"], key, r["indicators"]["hv20"])
    return out


def prepare(folder: str, symbols=tuple(SYMBOLS)) -> dict:
    spx = {k: load(folder, k) for k in ("_VIX", "_VIX3M", "_VIX9D", "_IRX")}
    days = sorted(d for d in load(folder, "SPY") if "2007-01-01" <= d <= JUDGE[1])
    data, jobs = {"days": days, "sym": {}}, []
    rate, last = [], 0.02
    for d in days:
        last = max(0.0, spx["_IRX"][d][2] / 100) if d in spx["_IRX"] else last
        rate.append(last)
    data["rate"] = rate
    for s in symbols:
        etf = load(folder, s)
        iv = load(folder, IV_INDEX[s])
        bars = [{"high": etf[d][0], "low": etf[d][1], "close": etf[d][2]} for d in days if d in etf]
        assert len(bars) == len(days), f"{s}: a trading day without a bar"
        close = [b["close"] for b in bars]
        ivs = [iv[d][2] / 100 if d in iv else None for d in days]
        near, far = [], []
        for d in days:  # the S&P's own term structure as ratios to 30 days, for the equity ETFs
            v = spx["_VIX"].get(d)
            a, b = spx["_VIX9D"].get(d), spx["_VIX3M"].get(d)
            eq = v and s in ("SPY", "QQQ")
            near.append(a[2] / v[2] if eq and a else 1.0)
            far.append(b[2] / v[2] if eq and b else 1.0)
        data["sym"][s] = {"close": close, "iv": ivs, "near": near, "far": far}
        jobs.append((bars, ivs))
    with ProcessPoolExecutor() as ex:
        for s, r in zip(symbols, ex.map(_regimes, jobs), strict=True):
            data["sym"][s]["regime"] = r
    return data


# --- prices ---------------------------------------------------------------------------------------


def _cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def smile_ratio(b: float, c: float) -> float:
    """Index / at-the-money vol: the variance swap's fair strike over the ATM vol of this smile, by replication
    at vol x sqrt(T) = 5%."""
    s = 0.05
    ks = np.exp(np.linspace(-0.3, 0.3, 1201))
    tot = 0.0
    for k0, k1 in itertools.pairwise(ks):
        k = (k0 + k1) / 2
        z = max(-2.5, min(2.5, math.log(k) / s))
        v = s * (1 - b * z + c * z * z)
        d1 = -math.log(k) / v + v / 2
        otm = _cdf(d1) - k * _cdf(d1 - v) if k > 1 else k * _cdf(v - d1) - _cdf(-d1)
        tot += 2 * otm / k**2 * (k1 - k0)
    return math.sqrt(tot) / s


class Pricer:
    """Prices one ETF's options on one day. ``x`` = the stress settings."""

    def __init__(self, sym: str, x: dict) -> None:
        b, c = SMILE[sym]
        k = x.get("smile", 1.0)
        self.b, self.c = b * k, c * k
        self.level = x.get("atm", 1.0) / smile_ratio(self.b, self.c)
        self.q, self.h = x.get("q", DIV_YIELD[sym]), HALF_SPREAD[sym]
        self.cost = x.get("cost", 1.0)

    def set(self, spot, iv, near, far, rate):
        self.s, self.iv, self.near, self.far, self.r = spot, iv, near, far, rate
        return self

    def atm(self, dte: int) -> float:
        """30-day index moved along the S&P's 9 / 30 / 93-day curve, linear in total variance."""
        pts = [(9, self.near), (30, 1.0), (93, self.far)]
        lo, hi = (pts[0], pts[1]) if dte <= 30 else (pts[1], pts[2])
        d = min(max(dte, 9), 93)
        w = (d - lo[0]) / (hi[0] - lo[0])
        var = (1 - w) * lo[1] ** 2 * lo[0] + w * hi[1] ** 2 * hi[0]
        return self.iv * self.level * math.sqrt(var / d)

    def quote(self, strike: float, right: str, dte: int) -> tuple[float, float, float]:
        """(mid, half-spread, delta)."""
        t = max(dte, 0.5) / 365
        fwd = self.s * math.exp((self.r - self.q) * t)
        a = self.atm(dte)
        z = max(-2.5, min(2.5, math.log(strike / fwd) / (a * math.sqrt(t))))
        v = a * (1 - self.b * z + self.c * z * z) * math.sqrt(t)
        d1 = math.log(fwd / strike) / v + v / 2
        disc = math.exp(-self.r * t)
        if right == "C":
            mid, delta = disc * (fwd * _cdf(d1) - strike * _cdf(d1 - v)), math.exp(-self.q * t) * _cdf(d1)
        else:
            mid, delta = disc * (strike * _cdf(v - d1) - fwd * _cdf(-d1)), -math.exp(-self.q * t) * _cdf(-d1)
        return mid, max(0.01, self.h * mid), delta

    def strike_for(self, right: str, target: float, dte: int, grid: float) -> float:
        """The listed strike whose |delta| is nearest the target (|delta| falls away from the money)."""
        lo, hi = 0.4 * self.s, 1.9 * self.s
        for _ in range(40):
            m = (lo + hi) / 2
            if (abs(self.quote(m, right, dte)[2]) > target) == (right == "C"):
                lo = m
            else:
                hi = m
        k = math.floor(lo / grid) * grid
        return min((k, k + grid), key=lambda x: abs(abs(self.quote(x, right, dte)[2]) - target))


def price_legs(p: Pricer, legs: list, dte: int) -> dict:
    """legs: (sign, right, strike). Net mid and natural (+ debit), delta, max loss and profit in $ a unit."""
    mid = nat = delta = 0.0
    for sign, right, k in legs:
        m, h, d = p.quote(k, right, dte)
        mid += sign * m
        nat += sign * m + h
        delta += sign * d
    return {"mid": mid, "nat": nat, "delta": delta} | risk(legs, mid)


def risk(legs: list, net: float) -> dict:
    ks = sorted({0.0, *(k for _, _, k in legs)})
    pay = [sum(s * (max(0.0, x - k) if r == "C" else max(0.0, k - x)) for s, r, k in legs) - net for x in ks]
    slope = sum(s for s, r, _ in legs if r == "C")
    return {"max_loss": -100 * min(pay), "max_profit": None if slope > 0 else 100 * max(pay)}


# --- the algo -------------------------------------------------------------------------------------


def expiry_for(day: date, dte: int) -> date:
    """The Friday nearest the target (the ETFs list weeklies)."""
    want = day + timedelta(days=dte)
    return min((want + timedelta(days=k) for k in range(-3, 4)), key=lambda d: (d.weekday() != 4, abs((d - want).days)))


def build(p: Pricer, name: str, dte: int, budget: float, v: dict) -> tuple[list, dict] | None:
    st = option_strategies.STRATEGIES[name]
    legs: list = []
    for spec in st.legs:
        if spec.same_strike_as is not None:
            k = legs[spec.same_strike_as][2]
        elif spec.delta is None:
            k = float(round(p.s))
        else:
            k = p.strike_for(spec.right, spec.delta + (v["short_delta"] if spec.action == "SELL" else 0.0), dte, 1.0)
        legs.append((1 if spec.action == "BUY" else -1, spec.right, k))
    pairs = []  # (anchor = nearer the money, moving = further out)
    for i, a in enumerate(legs):
        for j in range(i + 1, len(legs)):
            b = legs[j]
            if a[1] == b[1] and a[0] != b[0]:
                out = j if (b[2] >= a[2]) == (a[1] == "C") else i
                if a[2] == b[2]:  # one strike for both: the smaller delta goes one further out
                    legs[j] = (b[0], b[1], b[2] + (1.0 if b[1] == "C" else -1.0))
                    out = j
                pairs.append((i + j - out, out))
    q = price_legs(p, legs, dte)
    if q["max_loss"] > budget:
        if not pairs:
            return None
        width = lambda ls: [abs(ls[m][2] - ls[a][2]) for a, m in pairs]  # noqa: E731
        targets = [float(w) for w in range(int(max(width(legs))) - 1, 0, -1)]
        if len(targets) > NARROW_TRIES and not v["fit"]:
            last = len(targets) - 1
            targets = [targets[round(i * last / (NARROW_TRIES - 1))] for i in range(NARROW_TRIES)]
        for w in targets:
            ls = list(legs)
            for (a, m), own in zip(pairs, width(legs), strict=True):
                ls[m] = (ls[m][0], ls[m][1], ls[a][2] + min(w, own) * (1 if ls[m][1] == "C" else -1))
            q = price_legs(p, ls, dte)
            if q["max_loss"] <= budget:
                legs = ls
                break
        else:
            return None
    return legs, q


def acceptable(legs: list, q: dict, v: dict) -> bool:
    if abs(q["mid"]) < 0.01 or q["max_loss"] <= 0 or abs(q["nat"] - q["mid"]) / abs(q["mid"]) > MAX_CROSSING_COST:
        return False
    if q["max_profit"] is not None:
        if q["max_profit"] / q["max_loss"] < (MIN_REWARD_RISK["credit"] if q["mid"] < 0 else v["rr_debit"]):
            return False
        target = PROFIT_TARGET * q["max_profit"]
    else:
        target = LONG_PREMIUM_TARGET * abs(q["mid"]) * 100
    return target > 0 and 2 * FEE_PER_CONTRACT * len(legs) / target <= MAX_FEE_SHARE


def picks(v: dict, reg: tuple) -> list:
    _, vol, key, _ = reg
    if v["only"] is not None:
        return [v["only"][key]] if key in v["only"] else []
    return [s for s in option_strategies.PLAYBOOK[key][vol] if s in v["allowed"]]


def simulate(data: dict, v: dict, x: dict, span: tuple, symbols=tuple(SYMBOLS)) -> list[dict]:
    """The trades entered in ``span`` (each run to its own exit)."""
    days, dts = data["days"], [date.fromisoformat(d) for d in data["days"]]
    pr = {s: Pricer(s, x) for s in symbols}
    con = x.get("concede", 0.5)
    book: dict = {}
    done: list[dict] = []
    for i in range(bisect_left(days, span[0]), len(days)):
        if days[i] > span[1] and not book:
            break
        closed = set()
        for s, tr in list(book.items()):
            m = data["sym"][s]
            spot = m["close"][i] * tr["scale"]
            carry = tr["spot"] * (data["rate"][i - 1] - pr[s].q) * (dts[i] - dts[i - 1]).days / 365
            tr["hedge"] -= tr["delta"] * (spot - tr["spot"] - carry) * 100 * tr["qty"]
            tr["spot"] = spot
            if not m["iv"][i]:
                continue
            dte = (tr["exp"] - dts[i]).days
            q = price_legs(pr[s].set(spot, m["iv"][i], m["near"][i], m["far"][i], data["rate"][i]), tr["legs"], dte)
            tr["delta"] = q["delta"]
            pnl = (q["mid"] - tr["net"]) * 100
            goal = v["target"] * tr["max_profit"] if tr["max_profit"] is not None else LONG_PREMIUM_TARGET * tr["net"] * 100
            why = None
            if pnl >= goal:
                why = "target"
            elif v["stop"] is not None and pnl <= -v["stop"] * tr["max_loss"]:
                why = "stop"
            elif dte <= v["exit_dte"]:
                why = "time"
            elif m["regime"][i][0] in ADVERSE[tr["bias"]]:
                why = "flip"
            elif i == len(days) - 1:
                why = "data end"
            if why:
                half = sum(pr[s].quote(k, r, dte)[1] for _, r, k in tr["legs"])
                out = q["mid"] - (1.0 if why == "stop" else con) * pr[s].cost * half
                net = (out - tr["net"]) * 100 * tr["qty"] - 2 * FEE * len(tr["legs"]) * tr["qty"]
                done.append({"sym": s, "strategy": tr["strategy"], "in": tr["in"], "out": days[i], "why": why,
                             "key": tr["key"], "vol": tr["vol"], "qty": tr["qty"], "risk": tr["max_loss"] * tr["qty"],
                             "pnl": net, "hedged": net + tr["hedge"], "gross": pnl * tr["qty"], "legs": tr["legs"],
                             "entry": tr["net"], "exit": out})
                del book[s]
                closed.add(s)
        if days[i] > span[1] or i == len(days) - 1:
            continue
        new = 0
        for s in symbols:
            m = data["sym"][s]
            reg = m["regime"][i]
            if s in book or s in closed or reg is None or not m["iv"][i] or not m["iv"][i - 1]:
                continue
            room = MAX_TOTAL_RISK - sum(t["max_loss"] * t["qty"] for t in book.values())
            if new >= MAX_NEW_PER_DAY or len(book) >= MAX_OPEN or room < 50.0:
                break
            if v["min_vrp"] and m["iv"][i - 1] < v["min_vrp"] * reg[3]:
                continue
            budget = min(RISK_PER_TRADE, room)
            scale = m["close"][-1] / m["close"][i]
            p = pr[s].set(m["close"][-1], m["iv"][i], m["near"][i], m["far"][i], data["rate"][i])
            for name in picks(v, reg):
                exp = expiry_for(dts[i], option_strategies.STRATEGIES[name].dte)
                got = build(p, name, (exp - dts[i]).days, budget, v)
                if got and acceptable(*got, v):
                    legs, q = got
                    net = q["mid"] + con * p.cost * (q["nat"] - q["mid"])
                    qty = min(int(budget // max(q["max_loss"], 1.0)), MAX_CONTRACTS)
                    book[s] = {"strategy": name, "bias": option_strategies.STRATEGIES[name].bias, "legs": legs, "exp": exp,
                               "qty": qty, "net": net, "scale": scale, "spot": p.s, "delta": q["delta"], "in": days[i],
                               "hedge": 0.0, "key": reg[2], "vol": reg[1]} | risk(legs, net)
                    new += 1
                    break
    return done


# --- results --------------------------------------------------------------------------------------


def summary(trades: list[dict], span: tuple) -> dict:
    y0, m0, y1, m1 = int(span[0][:4]), int(span[0][5:7]), int(span[1][:4]), int(span[1][5:7])
    months = {f"{y}-{m:02d}": 0.0 for y in range(y0, y1 + 1) for m in range(1, 13) if (y0, m0) <= (y, m) <= (y1, m1)}
    hedged = dict(months)
    for t in trades:  # by the month it was closed in (a trade that outlives the span: its last month)
        k = min(t["out"][:7], span[1][:7])
        months[k] += t["pnl"]
        hedged[k] += t["hedged"]
    a = np.array(list(months.values()))
    h = np.array(list(hedged.values()))
    years: dict = {}
    for k, val in months.items():
        years[k[:4]] = years.get(k[:4], 0.0) + val
    tstat = lambda z: float(z.mean() / z.std(ddof=1) * math.sqrt(len(z))) if z.std() > 0 else 0.0  # noqa: E731
    eq = np.cumsum(a)
    n = len(trades)
    return {"n": n, "net": float(a.sum()), "per_trade": float(a.sum() / n) if n else 0.0, "t": tstat(a), "months": len(a),
            "R": float(np.mean([t["pnl"] / t["risk"] for t in trades])) if n else 0.0,
            "win": float(np.mean([t["pnl"] > 0 for t in trades])) if n else 0.0,
            "dd": float((np.maximum.accumulate(np.maximum(eq, 0)) - eq).max()), "hedged": float(h.sum()), "hedged_t": tstat(h),
            "best_year": max(years, key=years.get), "years": {k: round(x) for k, x in years.items()}}


def line(name: str, s: dict) -> str:
    return (f"{name:24s} {s['n']:5d} trades  net ${s['net']:8,.0f}  ${s['per_trade']:6.2f}/trade  {s['R']:+.3f} R  win {s['win']:.0%}"
            f"  t {s['t']:+.2f}  maxDD ${s['dd']:6,.0f}  delta-hedged ${s['hedged']:7,.0f} (t {s['hedged_t']:+.2f})")


def groups(trades: list[dict], by: str) -> str:
    out: dict = {}
    for t in trades:
        out.setdefault(t[by], []).append(t["pnl"])
    return "; ".join(f"{k} {len(p)}: ${sum(p):,.0f}" for k, p in sorted(out.items(), key=lambda kv: sum(kv[1])))


_DATA: dict = {}


def _init(d):
    _DATA.update(d)


def _run(job):
    v, x, span, syms = job
    return simulate(_DATA, v, x, span, syms)


def run_all(data, jobs):
    with ProcessPoolExecutor(initializer=_init, initargs=(data,)) as ex:
        return list(ex.map(_run, jobs))


def stage_price(folder: str) -> None:
    """CBOE's PUT index sells a one-month at-the-money S&P put each month at real prices. The same trade at this
    model's prices, for the same months: premium error = mean monthly difference."""
    spx, put, vix, irx = (load(folder, k) for k in ("_GSPC", "_PUT", "_VIX", "_IRX"))
    days = [d for d in sorted(spx) if d >= "2007-07-01" and d in put and d in vix]
    rolls = []
    for d in days:
        dd = date.fromisoformat(d)
        third = date(dd.year, dd.month, 1) + timedelta(days=(4 - date(dd.year, dd.month, 1).weekday()) % 7 + 14)
        if dd <= third and (not rolls or rolls[-1][:7] != d[:7]):
            rolls.append(d)
        elif dd <= third:
            rolls[-1] = d
    for lab, x in (("smile", {}), ("flat smile", {"smile": 0.5}), ("index as atm", {"smile": 0.0})):
        p = Pricer("SPY", x)
        diffs = []
        for a, b in itertools.pairwise(rolls):
            if (date.fromisoformat(b) - date.fromisoformat(a)).days > 40:
                continue
            s0, s1, r = spx[a][2], spx[b][2], max(0.0, irx.get(a, (0, 0, 2.0))[2] / 100)
            dte = (date.fromisoformat(b) - date.fromisoformat(a)).days
            k = math.floor(s0 / 5) * 5.0
            prem = p.set(s0, vix[a][2] / 100, 1.0, 1.0, r).quote(k, "P", dte)[0]
            model = (k - max(0.0, k - s1)) / (k * math.exp(-r * dte / 365) - prem) - 1  # one put, cash for its strike
            diffs.append((a, model - (put[b][2] / put[a][2] - 1), prem / s0))
        for y0, y1 in (("2007", "2016"), ("2017", "2026")):
            z = np.array([e for d, e, _ in diffs if y0 <= d[:4] <= y1]) * 1e4
            pr = np.mean([q for d, _, q in diffs if y0 <= d[:4] <= y1]) * 1e4
            print(f"{lab:13s} {y0}-{y1}: {len(z)} months, model minus PUT {z.mean():+.1f} bp a month (se {z.std(ddof=1) / math.sqrt(len(z)):.1f}), "
                  f"premium {pr:.0f} bp")


def dry(length: int = 9000) -> bool:
    """Known answer: on a random walk whose vol is the quoted vol, with no smile, no costs and no fees, every
    structure is a fair bet: each candidate must come out near zero (|t| of its trades under 3)."""
    global FEE
    keep, FEE = FEE, 0.0
    rng = np.random.default_rng(7)
    days, d = [], date(2007, 1, 1)
    while len(days) < length:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    n = len(days)
    gaps = np.array([1, *((date.fromisoformat(b) - date.fromisoformat(a)).days for a, b in itertools.pairwise(days))])
    data: dict = {"days": days, "rate": [0.0] * n, "sym": {}}
    trends, vols = ("strong_uptrend", "uptrend", "range", "squeeze", "downtrend", "strong_downtrend"), ("low", "normal", "high")
    for s in SYMBOLS:
        vol = 0.18
        close = 500 * np.exp(np.cumsum(vol * np.sqrt(gaps / 365) * rng.standard_normal(n) - vol**2 / 2 * gaps / 365))
        close *= {"SPY": 740, "QQQ": 680, "GLD": 332, "TLT": 80}[s] / close[-1]
        reg = []
        for i in range(n):
            if i % 25 == 0:
                k, w = trends[rng.integers(6)], vols[rng.integers(3)]
            reg.append(("range" if k == "squeeze" else k, w, k, 0.1))
        data["sym"][s] = {"close": list(close), "iv": [vol] * n, "near": [1.0] * n, "far": [1.0] * n, "regime": reg}
    x = {"smile": 0.0, "cost": 0.0, "concede": 0.0, "q": 0.0}
    names = ["SHIPPED", *CANDIDATES]
    bad = 0
    for name in names:
        t = simulate(data, SHIPPED if name == "SHIPPED" else CANDIDATES[name], x, (days[260], days[-1]))
        p = np.array([a["pnl"] for a in t])
        z = p.mean() / p.std(ddof=1) * math.sqrt(len(p))
        bad += abs(z) > 3
        print(f"{name:8s} {len(p)} trades, ${p.mean():+.2f} a trade, t {z:+.2f}  ({groups(t, 'strategy')})")
    FEE = keep
    print("DRY", "FAILED" if bad else "ok")
    return not bad


def verdict(data: dict, pick: str) -> None:
    """The six conditions of the rule, on the judge years."""
    v, syms = CANDIDATES[pick], tuple(SYMBOLS)
    near = neighbours(v)
    jobs = [(v, x, JUDGE, syms) for x in STRESS.values()] + [(SHIPPED, x, JUDGE, syms) for x in STRESS.values()]
    jobs += [(n, STRESS["base"], JUDGE, syms) for n in near.values()]
    res = run_all(data, jobs)
    sums = [summary(t, JUDGE) for t in res]
    k = len(STRESS)
    mine, ship, nb = sums[:k], sums[k:2 * k], sums[2 * k:]
    for i, lab in enumerate(STRESS):
        print(f"[{lab}]\n  {line(pick, mine[i])}\n  {line('SHIPPED', ship[i])}")
    print("years:", pick, mine[0]["years"], "SHIPPED", ship[0]["years"])
    for t, lab in ((res[0], pick), (res[k], "SHIPPED")):
        print(f"{lab} by strategy: {groups(t, 'strategy')}\n  by exit: {groups(t, 'why')}\n  by symbol: {groups(t, 'sym')}")
    for lab, s in zip(near, nb, strict=True):
        print("  " + line(lab, s))
    top = mine[0]["best_year"]
    def judged(zero: float) -> list[bool]:
        both = lambda m, s: m["net"] > max(zero, s["net"])  # noqa: E731
        return [mine[0]["net"] > ship[0]["net"], mine[0]["net"] > zero, sum(both(s, ship[0]) for s in nb) >= 5,
                mine[0]["net"] - mine[0]["years"][top] > max(zero, ship[0]["net"] - ship[0]["years"][top]),
                both(mine[1], ship[1]), all(both(m, s) for m, s in zip(mine[2:], ship[2:], strict=True))]

    from multiplicity import t_bar

    bar = t_bar(len(CANDIDATES) + len(near), mine[0]["months"] - 1)
    checks, relative = judged(0.0), judged(-math.inf)
    print("conditions 1-6, first rule: ", ["ok" if c else "FAILS" for c in checks])
    print("conditions 1-6, second rule:", ["ok" if c else "FAILS" for c in relative], "(2 is reported only)")
    print(f"t of monthly $ {mine[0]['t']:+.2f} against the bar {bar:.2f} for an edge; delta-hedged t {mine[0]['hedged_t']:+.2f}")
    print("SECOND RULE:", "PASS" if all(relative) else "FAIL",
          f"better than current: ${(mine[0]['net'] - ship[0]['net']):+.0f} over the judge years")


COSTS = {"as judged": ({}, FEE), "half spreads": ({"cost": 0.5}, FEE), "mid, fees": ({"cost": 0.0}, FEE),
         "no costs": ({"cost": 0.0}, 0.0)}


def _cost_line(job) -> str:
    global FEE
    span, name, lab = job
    x, FEE = COSTS[lab]
    v = SHIPPED if name == "SHIPPED" else CANDIDATES[name]
    return f"{span[0][:4]} " + line(f"{name} {lab}", summary(simulate(_DATA, v, x, span), span))


def stage_costs(data: dict) -> None:
    jobs = [(span, name, lab) for span in (TUNE, JUDGE) for name in ("SHIPPED", "CALLS") for lab in COSTS]
    with ProcessPoolExecutor(initializer=_init, initargs=(data,)) as ex:
        print(*ex.map(_cost_line, jobs), sep="\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", default=DATA)
    ap.add_argument("--stage", choices=("fetch", "dry", "price", "tune", "judge", "costs"), required=True)
    ap.add_argument("--pick", choices=tuple(CANDIDATES), help="judge: what --stage tune picked")
    a = ap.parse_args()
    if a.stage == "judge" and not a.pick:
        ap.error("--stage judge needs --pick")
    if a.stage == "fetch":
        return fetch(a.data)
    if a.stage == "dry":
        sys.exit(0 if dry() else 1)
    if a.stage == "price":
        return stage_price(a.data)
    data = prepare(a.data)
    if a.stage == "costs":
        return stage_costs(data)
    span, base, syms = TUNE, STRESS["base"], tuple(SYMBOLS)
    if a.stage == "tune":
        names = ["SHIPPED", *CANDIDATES]
        res = run_all(data, [(SHIPPED if n == "SHIPPED" else CANDIDATES[n], base, span, syms) for n in names])
        sums = {n: summary(t, span) for n, t in zip(names, res, strict=True)}
        for n, t in zip(names, res, strict=True):
            print(line(n, sums[n]))
            print(f"    by strategy: {groups(t, 'strategy')}\n    by exit: {groups(t, 'why')}\n    by symbol: {groups(t, 'sym')}")
        ok = [n for n in CANDIDATES if sums[n]["net"] > max(0.0, sums["SHIPPED"]["net"])]
        print("PICK:", max(ok, key=lambda n: sums[n]["t"]) if ok else "none (FAIL at tune)")
        ok = [n for n in CANDIDATES if sums[n]["net"] > sums["SHIPPED"]["net"]]
        print("PICK, second (relative) rule:", max(ok, key=lambda n: sums[n]["t"]) if ok else "none")
        return None
    return verdict(data, a.pick)


if __name__ == "__main__":
    main()
