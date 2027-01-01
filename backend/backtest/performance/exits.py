"""top_trade_rate exits replayed on 5-second bars: fetch the data, check the
replay against the real exits, and score exit ladders against the shipped one.

Each closed trade in the algo's journal (``logs/top_trade_rate_journal.csv``)
is replayed from its real entry (time, fill, side, shares, commission) along
IB's 5-second ``BID_ASK`` and ``TRADES`` bars (``data/ttr_5s/<day>/``, from
``fetch``), and 1-minute bars (``data/ttr_dyn``) where those end, to the 15:55
flatten (12:55 on an early close). The initial stop, the trail trigger and the trail's starting price are
the ones the algo really placed, read from its run logs (the stop is priced off
the entry *limit*, so it is not fill +- R). R is the distance the stop was sized
for, limit -> stop, with the limit recovered from the logged stop and the journal's
``stop_pct`` (the trigger no longer gives it: a short's converts a tick past the
all-cost line since XS1, 12-08, and any trade's does where the costs reach past
+0.5 R).

Shorts entered from 2026-11-30 (ST10) close at the touch once ``SHORT_TIME_STOP``
seconds have passed with the best price short of +0.5 R (the algo's ``stop_pct``
of the fill) and, for the exit as logged, IB's stop not yet converted; a challenger
ladder gets the same time stop (as PR #314 keeps ST10's own +0.5 R arm). These
trades (journal reason ``time``) are in the sample. Trade-bar highs and lows are clipped
to the bar's bid / ask range (bad prints). A stop fills at its price, or at the
bar's open if the bar gapped through it, less the half spread; the flatten
fills at the touch.

``Ladder`` is the exit family: the stop starts at the real stop; once the best
price is ``be_at`` R past the *cost line* (entry + both commissions + the half
spread + 2 bp: ``app.core.orders.costs.breakeven_stop``'s costs) it moves to the cost
line; each ``(at, lock)`` locks entry + lock R once the best is ``at`` R past
entry; from ``trail_at`` R it also trails the best by a width in R that widens
with the gain (``tiers``). A stop only ever tightens. ``exact=True`` is the
shipped IB adjustable stop as logged (trigger -> trail from the logged start,
one stop width behind the best, the software tiers).

Scores, per the objective set 2026-11-26: *failure* = never above the cost
line before the exit (the entry's doing: no exit changes it); *give-back* =
above the cost line, then ended a loss; *capture* = net gain / peak gain over
the trades that got above the cost line; mean / median R.

Validated 2026-11-27 on 11-24 / 11-25 (54 trades): replayed vs real R corr
+0.99, mean gap -0.024 R, mean |gap| 0.051 R.
"""

import csv
import datetime as dt
import glob
import math
import os
import re
import statistics as st
import time
from dataclasses import dataclass, field, replace

from app.core.market_calendar import close_shifted
from app.core.orders.costs import BREAKEVEN_SLIPPAGE_BPS, commission
from backtest import BACKEND_DIR, DATA_DIR, columnar

LOGS_DIR = os.path.join(BACKEND_DIR, "algo", "logs")  # read only
FIVE_SEC_DIR = os.path.join(DATA_DIR, "ttr_5s")
MINUTE_DIR = os.path.join(DATA_DIR, "ttr_dyn")
FLATTEN = dt.time(15, 55)  # on a normal day: ``flatten_at``
TIERS = ((1.0, 1.00), (2.0, 1.00), (3.3, 1.33), (5.3, 2.00), (8.0, 2.66))  # the algo's TRAIL_TIERS
# exits the replay models (not hand / outage closes). ``breakeven-stop`` = the ladder's broker stop at
# break-even (X5, 12-16 on): leaving it out would drop a trade from the sample by how it ended, the small winners.
MODELLED = ("stop", "breakeven-stop", "trail", "eod", "time")
SHORT_TIME_STOP = 600  # seconds: the algo's ST10 short time stop (TTR_SHORT_TIME_STOP) ...
SHORT_TIME_STOP_FROM = "2026-11-30"  # ... on its paper runs from this day
BREAKEVEN_FRACTION = 0.5  # the algo's: the time stop spares a short whose best reached +0.5 R

FILL = re.compile(
    r"\[(\d\d:\d\d:\d\d)\] \[(\w+)\] filled (long|short) (\d+) @ ([\d.]+) \| vol-scaled stop @ "
    r"([\d.]+).*?(?:stop -> trail from ([\d.]+) at ([\d.]+))?$"
)


# --- data ---


def flatten_at(day: str) -> dt.datetime:
    """The minute the algo closes everything that day: 15:55, moved by an early close (12:55)."""
    noon = dt.datetime.fromisoformat(f"{day}T12:00:00")
    return dt.datetime.combine(noon.date(), close_shifted(FLATTEN, noon))


def _read_bars(path: str, key_len: int) -> dict[str, tuple[float, float, float, float]]:
    out = {}
    if columnar.exists(path):
        for r in columnar.dict_rows(path):
            out[r["date"][:key_len]] = tuple(float(r[c]) for c in ("open", "high", "low", "close"))
    return out


@dataclass(frozen=True)
class Bar:
    ts: str  # 'YYYY-MM-DD HH:MM:SS', New York
    open: float
    high: float
    low: float
    close: float
    half_spread: float


def _bar(ts: str, t: tuple, q: tuple | None) -> Bar:
    o, h, lo, c = t
    hs = 0.0
    if q:  # BID_ASK bars: open = average bid, high = max ask, low = min bid, close = average ask
        h, lo = min(h, q[1]), max(lo, q[2])
        o, c = min(max(o, lo), h), min(max(c, lo), h)
        hs = max(0.0, (q[3] - q[0]) / 2)
    return Bar(ts, o, h, lo, c, hs)


def day_path(
    symbol: str, day: str, five_sec_dir: str = FIVE_SEC_DIR, minute_dir: str = MINUTE_DIR
) -> list[Bar]:
    """The day's bars, 5 s where fetched and 1 min elsewhere, oldest first."""
    t5 = _read_bars(os.path.join(five_sec_dir, day, f"{symbol}_trades.csv"), 19)
    q5 = _read_bars(os.path.join(five_sec_dir, day, f"{symbol}_bid_ask.csv"), 19)
    t1 = _read_bars(os.path.join(minute_dir, "1min", f"{symbol}.csv"), 16)
    q1 = _read_bars(os.path.join(minute_dir, "1min_bidask", f"{symbol}.csv"), 16)
    rows = [_bar(ts, t5[ts], q5.get(ts)) for ts in t5]
    covered = {ts[:16] for ts in t5}
    rows += [
        _bar(m + ":00", t1[m], q1.get(m)) for m in t1 if m.startswith(day) and m not in covered
    ]
    return sorted(rows, key=lambda b: b.ts)


def journal(days: list[str], logs_dir: str = LOGS_DIR, modelled: bool = True) -> list[dict]:
    with open(os.path.join(logs_dir, "top_trade_rate_journal.csv")) as f:
        rows = [
            r for r in csv.DictReader(f) if r["date"] in days and r["r_multiple"] and r["risk_usd"]
        ]
    return [r for r in rows if not modelled or r["reason"] in MODELLED]


def logged_orders(logs_dir: str = LOGS_DIR) -> dict[tuple[str, str, str], dict]:
    """{(day, symbol, 'HH:MM:SS'): {stop, start, trigger}} from the run logs."""
    out = {}
    for p in sorted(glob.glob(os.path.join(logs_dir, "top_trade_rate_2*.log"))):
        name = os.path.basename(p)
        cur = dt.date(int(name[15:19]), int(name[19:21]), int(name[21:23]))
        prev = None
        with open(p, errors="ignore") as f:
            for line in f:
                m = re.match(r"\[(\d\d:\d\d:\d\d)\]", line)
                if not m:
                    continue
                if prev and m.group(1) < prev:  # past midnight
                    cur += dt.timedelta(days=1)
                prev = m.group(1)
                hit = FILL.match(line.rstrip())
                if hit:
                    t, sym, _side, _sh, _px, stop, start, trig = hit.groups()
                    out[(str(cur), sym, t)] = {
                        "stop": float(stop),
                        "start": float(start) if start else None,
                        "trigger": float(trig) if trig else None,
                    }
    return out


def find_order(orders: dict, trade: dict) -> dict | None:
    hh, mm, ss = map(int, trade["entry_time"][:8].split(":"))
    base = hh * 3600 + mm * 60 + ss
    for d in (
        0,
        1,
        -1,
        2,
        -2,
        3,
        -3,
        4,
        -4,
        5,
        -5,
    ):  # the log line lands a second or two off the journal
        t = base + d
        key = (trade["date"], trade["symbol"], f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}")
        if key in orders:
            return orders[key]
    return None


# --- the exit family ---


@dataclass(frozen=True)
class Ladder:
    be_at: float = 0.5  # R past entry (or past the cost line: be_from_cost) that moves the stop to the cost line
    be_from_cost: bool = False  # the default Ladder() is the shipped exit: armed 0.5 R past entry
    locks: tuple[tuple[float, float], ...] = ()  # (at R, lock R) past entry
    trail_at: float = 0.5  # R past entry where the trail starts
    first_w: float = 1.0  # trail width (R) below the 3rd tier
    tiers: tuple = field(default=TIERS)
    exact: bool = False  # the shipped order as logged
    cut: float = (
        math.inf
    )  # early adverse cut: closed at the touch once the price is this many R past entry against
    # A live cut is software: it sees the touch, then sends a marketable order. ``cut_lag`` = seconds
    # until that order fills (at the open of the first bar starting that long after the touching bar
    # did; the broker stop works meanwhile and fills first if reached), ``cut_bp`` = extra slippage
    # (bp of the fill) on top of the half spread. 0 / 0 = the order rests at the cut like a stop.
    cut_lag: float = 0.0
    cut_bp: float = 0.0

    @classmethod
    def parse(cls, text: str) -> Ladder:
        """``be=0.05,lock=0.5:0.25,trail=1.5,w=0.5`` (lock may repeat; ``be`` counts R past the
        cost line, ``be_entry`` R past entry; ``cut=0.7`` closes at the touch 0.7 R against; ``cut_lag=S`` / ``cut_bp=B`` cost the cut's
        software detect-and-send: filled S seconds later, B bp worse)."""
        kw: dict = {"locks": []}
        for part in filter(None, (p.strip() for p in text.split(","))):
            k, v = part.split("=", 1)
            if k == "be":  # R past the cost line (where 'keep the mini gains' starts)
                kw["be_at"], kw["be_from_cost"] = float(v), True
            elif k == "be_entry":  # R past entry, as the shipped exit
                kw["be_at"], kw["be_from_cost"] = float(v), False
            elif k == "lock":
                a, b = v.split(":")
                kw["locks"].append((float(a), float(b)))
            elif k == "trail":
                kw["trail_at"] = float(v)
            elif k == "w":
                kw["first_w"] = float(v)
            elif k in ("cut", "cut_lag", "cut_bp"):
                kw[k] = float(v)
            else:
                raise ValueError(
                    f"unknown ladder field {k!r} (be, be_entry, lock, trail, w, cut, cut_lag, cut_bp)"
                )
        kw["locks"] = tuple(kw["locks"])
        return cls(**kw)


# The exit ladder top_trade_rate runs from 2026-12-16 (X5, TTR_EXIT_LADDER): the baseline for an exit
# challenger judged on those days (``exits replay --baseline x5``).
X5 = "be=0.05,lock=0.5:0.25,trail=1.5,w=0.5"
LADDER_FROM = (
    "2026-12-16"  # from this day the order as logged is the X5 ladder (``exact`` replays it)
)


def _width(mfe: float, tiers) -> float:
    w = tiers[0][1]
    for at, mult in tiers:
        if mfe >= at:
            w = mult
    return w


def sized_risk(side: int, stop: float, stop_pct: float) -> float:
    """$ per share the stop was sized for: limit -> stop, the limit recovered from the stop the algo
    placed, ``round(limit * (1 - side * stop_pct), 2)`` (``stop_pct`` in percent, as journaled)."""
    pct = stop_pct / 100
    return abs(stop / (1 - side * pct) - stop)


def time_stop_at(trade: dict, short_time_stop: int | None) -> str | None:
    """'YYYY-MM-DD HH:MM:SS' when the short time stop is due, None if it doesn't apply (a long, a day
    before ST10, or ``short_time_stop`` 0). ``short_time_stop`` None = as the algo ran."""
    if trade["side"] == "long":
        return None
    if short_time_stop is None:
        if trade["date"] < SHORT_TIME_STOP_FROM:
            return None
        short_time_stop = SHORT_TIME_STOP
    if short_time_stop <= 0:
        return None
    t = dt.datetime.fromisoformat(f"{trade['date']}T{trade['entry_time'][:8]}")
    return str(t + dt.timedelta(seconds=short_time_stop))


def _soft_ladder(side, stop, ladder, best, mfe, cost_line, entry, risk_r) -> float:
    """``stop`` tightened by ``ladder``'s break-even, locks and trail at the best price so far."""
    past = side * (best - cost_line) / risk_r if ladder.be_from_cost else mfe
    if past >= ladder.be_at:
        stop = _tighter(side, stop, cost_line)
    for at, lock in ladder.locks:
        if mfe >= at:
            stop = _tighter(side, stop, entry + side * lock * risk_r)
    if mfe >= ladder.trail_at:
        w = _width(mfe, ladder.tiers) * (ladder.first_w if mfe < ladder.tiers[2][0] else 1.0)
        stop = _tighter(side, stop, best - side * w * risk_r)
    return stop


def _cut_fill(side: int, cut: float, stop: float, ladder: Ladder, bars: list[Bar], n: int):
    """(price, why, when) of the cut seen in ``bars[n]``: at once at the touch (``cut_lag`` 0, as a
    resting stop), else at the open of the first bar starting ``cut_lag`` s after ``bars[n]`` did,
    unless a bar before it reaches the broker stop (which then fills); the last bar's close if the
    window ends first. Less the half spread, and ``cut_bp`` worse."""
    b = bars[n]
    px, why, when = (cut if side * (b.open - cut) > 0 else b.open), "cut", b.ts
    hs = b.half_spread
    if ladder.cut_lag > 0:
        due = dt.datetime.fromisoformat(b.ts) + dt.timedelta(seconds=ladder.cut_lag)
        px, hs, when = bars[-1].close, bars[-1].half_spread, bars[-1].ts
        for nb in bars[n + 1 :]:
            arrived = dt.datetime.fromisoformat(nb.ts) >= due
            # the resting stop first: reached before the cut's order arrives, or opened through
            # as it arrives (it was resting; the order wasn't)
            through = (nb.low if side > 0 else nb.high) if not arrived else nb.open
            if side * (through - stop) <= 0:
                p = stop if side * (nb.open - stop) > 0 else nb.open
                return p - side * nb.half_spread, "stop", nb.ts
            if arrived:
                px, hs, when = nb.open, nb.half_spread, nb.ts
                break
    return px - side * hs - side * px * ladder.cut_bp / 1e4, why, when


def replay(
    trade: dict,
    ladder: Ladder,
    path: list[Bar],
    order: dict | None,
    short_time_stop: int | None = None,
) -> dict | None:
    """One trade under ``ladder`` along ``path`` (the symbol's day); ``short_time_stop`` in seconds
    (None = as the algo ran, 0 = none)."""
    side = 1 if trade["side"] == "long" else -1
    entry = float(trade["entry_price"])
    shares = int(float(trade["shares"]))
    pct = float(trade["stop_pct"])
    risk_r = entry * pct / 100
    stop = entry - side * risk_r
    if order:  # the real stop; R = the distance it was sized for (limit -> stop)
        stop = order["stop"]
        risk_r = sized_risk(side, stop, pct)
    due = time_stop_at(trade, short_time_stop)
    arm = BREAKEVEN_FRACTION * pct / 100 * entry  # the algo's own time-stop arm ($ per share)
    start = f"{trade['date']} {trade['entry_time'][:8]}"
    first = max((i for i, b in enumerate(path) if b.ts <= start), default=None)
    if first is None or not risk_r or not shares:
        return None
    flatten = f"{flatten_at(trade['date']):%H:%M}"
    bars = [b for b in path[first:] if b.ts[11:16] <= flatten]
    if not bars:
        return None
    cost_line = entry + side * (
        2 * commission(shares, entry) / shares
        + bars[0].half_spread
        + entry * BREAKEVEN_SLIPPAGE_BPS / 1e4
    )
    # From LADDER_FROM the order as logged is the X5 ladder's: at the trigger IB moves the stop to the
    # level the log records (priced off the entry limit), then the software lock and trail as X5.
    x5 = ladder.exact and trade["date"] >= LADDER_FROM and order and order.get("trigger")
    soft = replace(Ladder.parse(X5), be_at=math.inf) if x5 else ladder
    best, above, armed = entry, False, False
    exit_px, why, when = None, "eod", bars[-1].ts
    for n, b in enumerate(bars):
        adverse, favourable = (b.low, b.high) if side > 0 else (b.high, b.low)
        if (
            n > 0
            and due
            and b.ts >= due
            and side * (best - entry) < arm
            and not (ladder.exact and armed and not x5)
        ):  # the short time stop: closed at the touch when it falls due
            exit_px = (b.open + b.close) / 2 - side * b.half_spread
            why, when = "time", b.ts
            break
        if (
            n > 0 and side * (adverse - stop) <= 0
        ):  # the stop first within a bar; never on the entry bar
            exit_px = (stop if side * (b.open - stop) > 0 else b.open) - side * b.half_spread
            why, when = "stop", b.ts
            break
        cut = entry - side * ladder.cut * risk_r
        if (
            n > 0 and side * (adverse - cut) <= 0 and side * (cut - stop) > 0
        ):  # the early cut, while the stop is still beyond it: a marketable exit at the touch
            exit_px, why, when = _cut_fill(side, cut, stop, ladder, bars, n)
            break
        if side * (favourable - best) > 0:
            best = favourable
        above = above or side * (best - cost_line) > 0
        mfe = side * (best - entry) / risk_r
        new = stop
        if x5:
            armed = armed or side * (best - order["trigger"]) >= 0
            new = _soft_ladder(
                side,
                _tighter(side, new, order["start"]) if armed else new,
                soft,
                best,
                mfe,
                cost_line,
                entry,
                risk_r,
            )
        elif ladder.exact and order and order.get("trigger"):
            armed = armed or side * (best - order["trigger"]) >= 0
            if armed:
                new = _tighter(
                    side, new, order["start"], best - side * _width(mfe, ladder.tiers) * risk_r
                )
        else:
            new = _soft_ladder(side, new, ladder, best, mfe, cost_line, entry, risk_r)
        stop = new
    if exit_px is None:
        last = bars[-1]
        exit_px = (last.open + last.close) / 2 - side * last.half_spread
    fee = float(trade["commission"]) if trade["commission"] else 2 * commission(shares, entry)
    net = side * (exit_px - entry) * shares - fee
    risk = float(trade["risk_usd"]) or risk_r * shares
    return {
        "R": net / risk,
        "net": net,
        "peak": side * (best - entry) * shares - fee,
        "above": above,
        "why": why,
        "exit_time": when,
        "real": float(trade["r_multiple"]),
        "day": trade["date"],
        "symbol": trade["symbol"],
        "logged_order": order is not None,
    }


def _tighter(side: int, *levels: float) -> float:
    return max(levels) if side > 0 else min(levels)


def score(results: list[dict]) -> dict:
    n = len(results)
    up = [x for x in results if x["above"]]
    peak = sum(x["peak"] for x in up)
    rs = [x["R"] for x in results]
    return {
        "n": n,
        "failure": sum(not x["above"] for x in results) / n,
        "give_back": sum(x["net"] < 0 for x in up) / len(up) if up else float("nan"),
        "capture": sum(x["net"] for x in up) / peak if peak > 0 else float("nan"),
        "mean_r": st.mean(rs),
        "median_r": st.median(rs),
    }


def corr(a: list[float], b: list[float]) -> float:
    ma, mb = st.mean(a), st.mean(b)
    den = math.sqrt(sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b))
    return (
        sum((x - ma) * (y - mb) for x, y in zip(a, b, strict=True)) / den if den else float("nan")
    )


def run(
    days: list[str],
    ladder: Ladder,
    logs_dir: str = LOGS_DIR,
    short_time_stop: int | None = None,
    **dirs,
) -> list[dict]:
    orders = logged_orders(logs_dir)
    paths: dict = {}
    out = []
    for t in journal(days, logs_dir):
        key = (t["symbol"], t["date"])
        if key not in paths:
            paths[key] = day_path(t["symbol"], t["date"], **dirs)
        x = replay(t, ladder, paths[key], find_order(orders, t), short_time_stop)
        if x:
            out.append(x)
    return out


def compare(
    days: list[str],
    challenger: Ladder,
    logs_dir: str = LOGS_DIR,
    baseline: Ladder | None = None,
    **dirs,
) -> dict:
    """Validity of the replay (exact shipped vs the journal), then the challenger vs the baseline
    on the same trades: ``baseline`` (e.g. ``X5``, the exit the algo runs from 2026-12-16), by
    default the pre-ladder shipped exit (``Ladder()``, all-cost start)."""
    exact = run(days, Ladder(exact=True), logs_dir, **dirs)
    shipped = run(days, baseline or Ladder(), logs_dir, **dirs)
    chal = run(days, challenger, logs_dir, **dirs)
    diff = [c["R"] - s["R"] for c, s in zip(chal, shipped, strict=True)]
    sd = st.stdev(diff) if len(diff) > 2 else 0.0
    loo = (sum(diff) - max(diff, key=abs)) / (len(diff) - 1) if len(diff) > 1 else float("nan")
    return {
        "baseline": _label(baseline) if baseline else "pre-ladder shipped, all-cost start",
        "validity": {
            "n": len(exact),
            "corr": corr([x["R"] for x in exact], [x["real"] for x in exact])
            if len(exact) > 2
            else float("nan"),
            "mean_gap": st.mean(x["R"] - x["real"] for x in exact) if exact else float("nan"),
            "mean_abs_gap": st.mean(abs(x["R"] - x["real"]) for x in exact)
            if exact
            else float("nan"),
            "logged_orders": sum(x["logged_order"] for x in exact),
        },
        "exact_shipped": score(exact) if exact else {},
        "shipped": score(shipped) if shipped else {},
        "challenger": score(chal) if chal else {},
        "diff_mean": st.mean(diff) if diff else float("nan"),
        "diff_without_largest": loo,
        "paired_t": st.mean(diff) / (sd / math.sqrt(len(diff))) if sd else 0.0,
        "per_day": {
            d: (
                st.mean(c["R"] for c in chal if c["day"] == d),
                st.mean(s["R"] for s in shipped if s["day"] == d),
            )
            for d in days
            if any(c["day"] == d for c in chal)
        },
    }


def format_report(days: list[str], ladder: Ladder, res: dict) -> str:
    v = res["validity"]
    lines = [
        f"top_trade_rate exits, {','.join(days)}",
        f"  replay validity (shipped as logged vs real): n {v['n']}, corr {v['corr']:+.2f}, mean gap "
        f"{v['mean_gap']:+.3f} R, mean |gap| {v['mean_abs_gap']:.3f} R, logged orders {v['logged_orders']}",
        f"  {'':28}{'mean R':>8}{'median':>8}{'failure':>9}{'give-back':>11}{'capture':>9}",
    ]
    for name, key in (
        ("shipped as logged", "exact_shipped"),
        (
            "baseline" if res.get("baseline", "").startswith("be") else "shipped, all-cost start",
            "shipped",
        ),
        ("challenger", "challenger"),
    ):
        s = res[key]
        if s:
            lines.append(
                f"  {name:28}{s['mean_r']:+8.3f}{s['median_r']:+8.3f}{s['failure']:9.0%}{s['give_back']:11.0%}{s['capture']:+9.0%}"
            )
    lines.append(
        f"  baseline: {res.get('baseline', 'pre-ladder shipped, all-cost start')}",
    )
    lines.append(
        f"  challenger ({_label(ladder)}) - baseline: {res['diff_mean']:+.3f} R/trade, without the largest "
        f"{res['diff_without_largest']:+.3f}, paired t {res['paired_t']:+.2f}"
    )
    for name, label in (("challenger", _label(ladder)), ("baseline", res.get("baseline", ""))):
        if RESTING_CUT in label:
            lines.append(
                f"  WARNING: the {name}'s cut fills like a resting stop (cut_lag=0, cut_bp=0); a live cut is "
                "software: set cut_lag / cut_bp"
            )
    for d, (c, s) in res["per_day"].items():
        lines.append(f"    {d}: challenger {c:+.3f} vs baseline {s:+.3f}")
    return "\n".join(lines)


RESTING_CUT = "cut_lag=0,cut_bp=0"  # in a label: the cut is costed as a resting stop


def _label(ladder: Ladder) -> str:
    locks = ",".join(f"lock={a:g}:{b:g}" for a, b in ladder.locks)
    be = f"be={ladder.be_at:g}" if ladder.be_from_cost else f"be_entry={ladder.be_at:g}"
    # a cut always shows how it was filled: cut_lag=0,cut_bp=0 = a resting stop's fill, which flatters a
    # software cut, so an unlabelled result can't pass for a costed one
    cut = (
        f"cut={ladder.cut:g},cut_lag={ladder.cut_lag:g},cut_bp={ladder.cut_bp:g}"
        if math.isfinite(ladder.cut)
        else ""
    )
    return ",".join(
        x for x in (be, locks, f"trail={ladder.trail_at:g}", f"w={ladder.first_w:g}", cut) if x
    )


# --- fetch ---


def fetch_windows(days: list[str], logs_dir: str = LOGS_DIR, extra_minutes: int = 60) -> dict:
    """{(day, symbol): [(start, end)]}: each trade's entry .. exit + extra, to the minute after the flatten, merged
    per symbol-day."""
    out: dict = {}
    for t in journal(days, logs_dir, modelled=False):
        day = t["date"]
        a = dt.datetime.fromisoformat(f"{day}T{t['entry_time'][:5]}:00")
        b = min(
            dt.datetime.fromisoformat(f"{day}T{t['exit_time'][:8]}")
            + dt.timedelta(minutes=extra_minutes),
            flatten_at(day) + dt.timedelta(minutes=1),
        )
        if b > a:
            out.setdefault((day, t["symbol"]), []).append([a, b])
    for key, spans in out.items():
        spans.sort()
        merged = [spans[0]]
        for a, b in spans[1:]:
            if a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        out[key] = [tuple(s) for s in merged]
    return out


def fetch_requests(windows: dict) -> list[tuple[str, str, dt.datetime, bool]]:
    """(day, symbol, end, quotes) per 1-hour request, both bar types."""
    out = []
    for (day, sym), spans in sorted(windows.items()):
        for a, b in spans:
            end = b
            while end > a:
                out += [(day, sym, end, True), (day, sym, end, False)]
                end -= dt.timedelta(hours=1)
    return out


def save_bars(path: str, bars: list[dict]) -> None:
    rows = {}
    if columnar.exists(path):
        rows = {r["date"]: r for r in columnar.dict_rows(path)}
    for b in bars:
        rows[b["date"]] = {k: b[k] for k in ("date", "open", "high", "low", "close", "volume")}
    columnar.write_rows(
        path, ["date", "open", "high", "low", "close", "volume"], (rows[k] for k in sorted(rows))
    )


def fetch(
    days: list[str],
    backend: str,
    out_dir: str = FIVE_SEC_DIR,
    logs_dir: str = LOGS_DIR,
    spacing: float = 11.0,
    say=print,
) -> int:
    """5-second bars of every trade window via the backend (IB pacing for bars
    of 30 s or less: under 60 requests per 10 minutes, so ``spacing`` apart)."""
    import httpx

    reqs = fetch_requests(fetch_windows(days, logs_dir))
    say(f"{len(reqs)} requests (~{len(reqs) * spacing / 60:.0f} min)")
    with httpx.Client(base_url=backend, timeout=120) as http:
        for n, (day, sym, end, quotes) in enumerate(reqs, 1):
            params = {
                "bar_size": "5 secs",
                "duration": "3600 S",
                "end": end.isoformat(),
                "use_rth": "true",
                "quotes": "true" if quotes else "false",
            }
            try:
                body = http.get(f"/market/history/{sym}", params=params).json()
                data = body.get("data") if body.get("success") else None
                bars = data["bars"] if isinstance(data, dict) else data
                if bars:
                    save_bars(
                        os.path.join(
                            out_dir, day, f"{sym}_{'bid_ask' if quotes else 'trades'}.csv"
                        ),
                        bars,
                    )
                say(
                    f"{n}/{len(reqs)} {day} {sym} {end:%H:%M} {'quotes' if quotes else 'trades'} {len(bars or [])}"
                )
            except Exception as e:  # one failed window must not stop the rest
                say(f"{n}/{len(reqs)} {day} {sym} {end:%H:%M} failed: {e}")
            if n < len(reqs):
                time.sleep(spacing)
    return len(reqs)
