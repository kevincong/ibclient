"""Data quality of recorded tick days, before any judge reads them.

``python -m backtest tickcheck [DAY ...]`` reads each symbol's quotes and trades of a day
(``ticks.read``: CSV, gzip or Parquet) and reports what would silently bend a tick judge:

- order: the judges look quotes up with a binary search on time, so a quote stamped before the
  one written ahead of it gives wrong lookups; also repeated rows (a recorder re-read);
- quotes that are crossed (bid > ask) or locked (bid = ask): the judges drop them, so many of them
  thin the day; prices / sizes that aren't positive; prices off the $0.01 grid (at or above $1);
- coverage of the regular session: the first and last quote vs the open and the close (a recorder
  started late or died early), the longest silence between quotes, the count of silences > 60 s;
- prints far outside the prevailing quote (more than 5 ticks beyond it; IB stamps many prints
  to the whole second, so a print is compared with the widest quote of the second around it),
  regular session only: outside it most prints are FINRA Form T reports, away from the quote
  by nature (their share is the ``ext_far_prints`` stat);
- the quote values and prints are judged on the regular session (the judges' window); a
  one-sided row outside it (the stream's first row at 04:00 has an ask of 0) is counted in
  ``ext_bad_quotes``, not failed;
- context, never a problem: spread in ticks (median, share at one tick), unreported prints,
  sub-penny prints (midpoint and retail executions are legitimately fractional), and
  ``ext_max_silence_s`` / ``ext_max_silence_at``: the longest stretch of the extended sessions
  with neither a quote nor a print, which is what the Tick Recorder's staleness alert sees (its
  newest file's age). On 11-30 it was under 35 s for SPY / QQQ: quotes paused for up to
  110 s in 17:00-18:00 (the index futures' daily break; the prints then still fell inside the
  last quote, so the quote held still rather than went missing) while prints kept coming.

Each check is OK, WARN or FAIL; the exit status is 1 when anything FAILs. Thresholds are for
SPY / QQQ class names, which quote many times a second in the regular session.
"""

import os
from bisect import bisect_left, bisect_right
from datetime import date, datetime
from itertools import pairwise

from app.core.market_calendar import NY, RTH_OPEN, is_trading_day, rth_close

from . import ticks as T

TICK = 0.01
GAP_WARN, GAP_FAIL = 60.0, 300.0  # seconds without a quote in the regular session
EDGE = 60.0  # the first / last regular-session quote may be this far from the open / close
FAR_TICKS = 5  # a print this many ticks beyond the quote is "outside"


def _rate(n: int, d: int) -> float:
    return n / d if d else 0.0


def _off_grid(p: float) -> bool:
    return p >= 1 and abs(p * 100 - round(p * 100)) > 1e-6


def _level(value: float, warn: float, fail: float) -> str:
    return "FAIL" if value > fail else "WARN" if value > warn else "OK"


def _ext_silence(q: list, t: list, o: float, c: float, stats: dict) -> None:
    """The longest stretch outside the regular session without a quote or a print. The step
    across the regular session (last pre-market row -> first after-hours row) isn't one."""
    ext = sorted(r["ts"] for rows in (q, t) for r in rows if not o <= r["ts"] <= c)
    gaps = [(b - a, a) for a, b in pairwise(ext) if not (a < o and b > c)]
    if not gaps:
        return
    big, at = max(gaps)
    stats["ext_max_silence_s"] = round(big, 1)
    stats["ext_max_silence_at"] = datetime.fromtimestamp(at, NY).strftime("%H:%M:%S")


def check(day, symbol: str, root: str = T.TICK_DIR) -> dict:
    """-> {"stats": {...}, "checks": [(level, name, text)]} for one symbol-day."""
    q = T.read(day, symbol, "quotes", root)
    t = T.read(day, symbol, "trades", root)
    checks: list[tuple[str, str, str]] = []
    stats: dict = {"quotes": len(q), "trades": len(t)}
    d = date.fromisoformat(str(day))
    trading = is_trading_day(d)
    o = datetime.combine(d, RTH_OPEN, NY).timestamp()
    c = datetime.combine(d, rth_close(d), NY).timestamp() if trading else o

    def regular(ts: float) -> bool:
        """In the regular session (every row on a non-trading day): what the judges read."""
        return not trading or o <= ts <= c

    if not q:
        checks.append(("FAIL", "files", "no quotes recorded"))
        return {"stats": stats, "checks": checks}

    # order and repeats
    back = sum(1 for a, b in pairwise(q) if b["ts"] < a["ts"])
    rep = sum(1 for a, b in pairwise(q) if a == b)
    tback = sum(1 for a, b in pairwise(t) if b["ts"] < a["ts"])
    checks.append(
        (
            "FAIL" if back or tback else "OK",
            "order",
            f"{back} quotes and {tback} prints stamped before the row ahead of them",
        )
    )
    checks.append(
        (_level(_rate(rep, len(q)), 0.001, 0.05), "repeats", f"{rep} quote rows repeated")
    )

    # quote sanity
    crossed = sum(1 for r in q if r["bid"] > r["ask"])
    locked = sum(1 for r in q if r["bid"] == r["ask"])
    bad_rows = [
        r for r in q if r["bid"] <= 0 or r["ask"] <= 0 or r["bid_size"] < 0 or r["ask_size"] < 0
    ]
    bad = sum(1 for r in bad_rows if regular(r["ts"]))
    stats["ext_bad_quotes"] = len(bad_rows) - bad
    off = sum(1 for r in q if _off_grid(r["bid"]) or _off_grid(r["ask"]))
    checks.append(
        (
            _level(_rate(crossed + locked, len(q)), 0.001, 0.02),
            "crossed",
            f"{crossed} crossed and {locked} locked quotes of {len(q)} ({_rate(crossed + locked, len(q)):.2%})",
        )
    )
    checks.append(
        (
            "FAIL" if bad else "OK",
            "values",
            f"{bad} regular-session quotes with a price or size <= 0 (a one-sided row: a bid of 0 "
            f"passes the judges' ask > bid filter), {stats['ext_bad_quotes']} outside it",
        )
    )
    checks.append(
        (_level(_rate(off, len(q)), 0.0, 0.001), "grid", f"{off} quotes off the $0.01 grid")
    )

    # regular-session coverage
    if trading:
        ts = [r["ts"] for r in q]
        i, j = bisect_left(ts, o), bisect_right(ts, c)
        rth = q[i:j] if not back else [r for r in q if o <= r["ts"] <= c]
        stats["rth_quotes"] = len(rth)
        if not rth:
            checks.append(("FAIL", "coverage", "no quote in the regular session"))
        else:
            first, last = rth[0]["ts"] - o, c - rth[-1]["ts"]
            gaps = [b["ts"] - a["ts"] for a, b in pairwise(rth)]
            big = max(gaps, default=0.0)
            stats["max_gap_s"] = round(big, 1)
            lvl = "FAIL" if first > EDGE or last > EDGE else "OK"
            checks.append(
                (
                    lvl,
                    "coverage",
                    f"first quote {first:.0f} s after the open, last {last:.0f} s before the close",
                )
            )
            checks.append(
                (
                    _level(big, GAP_WARN, GAP_FAIL),
                    "gaps",
                    f"longest silence {big:.0f} s, {sum(g > GAP_WARN for g in gaps)} over {GAP_WARN:.0f} s",
                )
            )
            spreads: dict[int, int] = {}
            for r in rth:
                if r["ask"] > r["bid"]:
                    k = round((r["ask"] - r["bid"]) / TICK)
                    spreads[k] = spreads.get(k, 0) + 1
            n = sum(spreads.values())
            if n:
                acc, med = 0, 0
                for k in sorted(spreads):
                    acc += spreads[k]
                    if acc * 2 >= n:
                        med = k
                        break
                stats["spread_median_ticks"] = med
                stats["spread_one_tick"] = round(_rate(spreads.get(1, 0), n), 3)

    if trading:
        _ext_silence(q, t, o, c, stats)

    # prints against the quote
    if t:
        ts = [r["ts"] for r in q]
        far = n = ext_far = ext_n = 0
        for r in t:
            if r["unreported"]:
                continue
            inside = regular(r["ts"])
            a, b = bisect_left(ts, r["ts"] - 1) - 1, bisect_right(ts, r["ts"] + 1)
            window = q[max(a, 0) : b]
            if not window:
                continue
            good = [w for w in window if w["bid"] > 0 and w["ask"] > 0]
            if not good:
                continue
            lo = min(w["bid"] for w in good) - FAR_TICKS * TICK
            hi = max(w["ask"] for w in good) + FAR_TICKS * TICK
            away = not lo <= r["price"] <= hi
            if inside:
                n, far = n + 1, far + away
            else:
                ext_n, ext_far = ext_n + 1, ext_far + away
        checks.append(
            (
                _level(_rate(far, n), 0.005, 0.05),
                "prints",
                f"{far} of {n} reported regular-session prints more than {FAR_TICKS} ticks "
                "outside the quote",
            )
        )
        # Context only: outside regular hours most reported prints are FINRA TRF reports with
        # the Form T condition, off-exchange and often away from the lit quote (11-30
        # pre-market: about half of SPY's / QQQ's).
        stats["ext_far_prints"] = round(_rate(ext_far, ext_n), 3)
        stats["unreported"] = round(_rate(sum(1 for r in t if r["unreported"]), len(t)), 3)
        stats["subpenny_prints"] = round(
            _rate(sum(1 for r in t if _off_grid(r["price"])), len(t)), 3
        )
        tbad = sum(1 for r in t if r["price"] <= 0 or r["size"] < 0)
        if tbad:
            checks.append(("FAIL", "values", f"{tbad} prints with a price <= 0 or a size < 0"))
    else:
        checks.append(("WARN", "prints", "no prints recorded"))
    return {"stats": stats, "checks": checks}


def symbols_on(day, root: str = T.TICK_DIR) -> list[str]:
    folder = os.path.join(root, str(day))
    if not os.path.isdir(folder):
        return []
    return sorted({f.split("_quotes")[0] for f in os.listdir(folder) if "_quotes." in f})


def days(root: str = T.TICK_DIR) -> list[str]:
    if not os.path.isdir(root):
        return []
    return sorted(d for d in os.listdir(root) if len(d) == 10 and d[4] == "-" and d[7] == "-")


def report(day_list, root: str = T.TICK_DIR, symbols=None) -> tuple[str, bool]:
    """-> (printable report, True when nothing FAILed)."""
    lines, ok = [], True
    for day in day_list:
        for sym in symbols or symbols_on(day, root):
            res = check(day, sym, root)
            worst = max(
                (c[0] for c in res["checks"]), key=["OK", "WARN", "FAIL"].index, default="OK"
            )
            ok &= worst != "FAIL"
            info = ", ".join(f"{k} {v}" for k, v in res["stats"].items())
            lines.append(f"{day} {sym}: {worst} ({info})")
            lines += [
                f"  [{lvl}] {name}: {text}" for lvl, name, text in res["checks"] if lvl != "OK"
            ]
    if not lines:
        lines.append("no tick days found")
        ok = False
    return "\n".join(lines), ok
