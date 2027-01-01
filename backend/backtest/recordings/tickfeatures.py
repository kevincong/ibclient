"""Per-second features from recorded tick days, for short-horizon research on SPY / QQQ.

``python -m backtest tickfeatures DAY [--symbols SPY,QQQ] --out DIR`` reads a day's quotes and prints
(``ticks.read``: CSV, gzip or Parquet) and writes one row per second of the regular session to
``DIR/<DAY>_<SYMBOL>.csv``. Each row describes the market at the END of that second, from rows stamped
at or before it (nothing later), plus forward returns kept apart as labels:

- quote state: ``mid``, ``spread_bp``, ``bid_size`` / ``ask_size`` (shares; round lots only, see
  docs/data.md), ``l1_imb`` = (bid_size - ask_size) / (bid_size + ask_size), ``micro_bp`` = the
  size-weighted microprice minus the mid, in bp of the mid; ``quote_age_s``; ``quote_updates`` in the
  second. A crossed, locked or one-sided quote doesn't replace the last good one;
- trade flow in the second: ``buy_vol`` / ``sell_vol`` (reported prints classified as
  ``app.core.market.trade_flow.classify_trades`` does: Lee-Ready against the quote prevailing at the print, at most
  2 s old, else the tick test), ``unreported_vol`` (mostly odd lots: IB flags every one), ``prints``;
- rolling: ``flow_imb_5`` / ``flow_imb_30`` = (buy - sell) / (buy + sell) volume over the last 5 / 30 s
  (empty when nothing traded), ``ret_5`` / ``ret_30`` = the mid's move over the last 5 / 30 s, bp;
- labels, NOT features: ``fwd_1`` / ``fwd_5`` / ``fwd_30`` / ``fwd_60`` = the mid's move to the end of the
  second h seconds later, bp (empty past the close).

The command also prints, per symbol, the rows written, the share of seconds with a fresh quote and each
feature's correlation with ``fwd_5`` and ``fwd_30``: a description, not a test. A study that uses these
features judges them on days it didn't look at, under its own pre-registered rule.
"""

import csv
import math
import os
from bisect import bisect_right
from datetime import date, datetime

from app.core.market.trade_flow import MAX_QUOTE_AGE
from app.core.market_calendar import NY, RTH_OPEN, is_trading_day, rth_close
from backtest.recordings import ticks as T

QUOTE_AGE_S = MAX_QUOTE_AGE.total_seconds()
FLOW_WINDOWS = (5, 30)
BACK = (5, 30)
FORWARD = (1, 5, 30, 60)
FEATURES = (
    [
        "mid",
        "spread_bp",
        "bid_size",
        "ask_size",
        "l1_imb",
        "micro_bp",
        "quote_age_s",
        "quote_updates",
        "buy_vol",
        "sell_vol",
        "unreported_vol",
        "prints",
    ]
    + [f"flow_imb_{w}" for w in FLOW_WINDOWS]
    + [f"ret_{b}" for b in BACK]
)
LABELS = [f"fwd_{h}" for h in FORWARD]
FIELDS = ["ts", "ny", *FEATURES, *LABELS]


def _good(q: dict) -> bool:
    return 0 < q["bid"] < q["ask"] and q["bid_size"] > 0 and q["ask_size"] > 0


def classify(trades: list[dict], quotes: list[dict]) -> list[int]:
    """Side per print (+1 buy, -1 sell, 0 unknown), the rule of ``order_flow.classify_trades`` on float
    timestamps (the tick files are too large for its datetime objects). Inputs are in time order."""
    qts = [q["ts"] for q in quotes]
    out = []
    last_price, last_side = None, 0
    for t in trades:
        side = 0
        i = bisect_right(qts, t["ts"]) - 1
        if i >= 0:
            q = quotes[i]
            if t["ts"] - q["ts"] <= QUOTE_AGE_S and 0 < q["bid"] <= q["ask"]:
                mid = (q["bid"] + q["ask"]) / 2
                if t["price"] >= q["ask"] or t["price"] > mid:
                    side = 1
                elif t["price"] <= q["bid"] or t["price"] < mid:
                    side = -1
        if side == 0 and last_price is not None:
            side = 1 if t["price"] > last_price else -1 if t["price"] < last_price else last_side
        out.append(side)
        if t["price"] != last_price:
            last_price = t["price"]
        last_side = side or last_side
    return out


def _bp(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None or b <= 0 else (a / b - 1) * 1e4


def features(day, symbol: str, root: str = T.TICK_DIR) -> list[dict]:
    """One row per second of the regular session (the end of each second, open + 1 s .. close).

    Streams the day (``ticks.iter_rows``): quotes and prints are both in time order, so each print
    is classified against the latest quote stamped at or before it as the two streams are merged,
    exactly as ``classify`` does with the whole day in memory, but in a few MB instead of ~5 GB."""
    d = date.fromisoformat(str(day))
    if not is_trading_day(d):
        return []
    o = datetime.combine(d, RTH_OPEN, NY).timestamp()
    c = datetime.combine(d, rth_close(d), NY).timestamp()
    quotes = T.iter_rows(day, symbol, "quotes", root)
    trades = T.iter_rows(day, symbol, "trades", root)
    q_next = next(quotes, None)
    t_next = next(trades, None)
    prevailing = None  # latest quote at or before the current time, good or not (classify's rule)
    last = None  # latest good quote
    last_price, last_side = None, 0
    seconds = int(c - o)
    rows: list[dict] = []
    flow = []  # per second: (buy, sell)

    def take_quote(end: float) -> bool:
        """Consume the next quote; True if it falls inside the second ending at ``end``."""
        nonlocal q_next, prevailing, last
        q = q_next
        assert q is not None
        prevailing = q
        if _good(q):
            last = q
        q_next = next(quotes, None)
        return q["ts"] > end - 1

    for k in range(1, seconds + 1):
        end = o + k
        updates = 0
        buy = sell = unrep = 0.0
        n = 0
        while t_next is not None and t_next["ts"] <= end:
            tr = t_next
            # the quote prevailing at the print: every quote stamped at or before it
            while q_next is not None and q_next["ts"] <= tr["ts"]:
                updates += take_quote(end)
            side = 0
            q = prevailing
            if q is not None and tr["ts"] - q["ts"] <= QUOTE_AGE_S and 0 < q["bid"] <= q["ask"]:
                mid = (q["bid"] + q["ask"]) / 2
                if tr["price"] >= q["ask"] or tr["price"] > mid:
                    side = 1
                elif tr["price"] <= q["bid"] or tr["price"] < mid:
                    side = -1
            if side == 0 and last_price is not None:
                side = (
                    1 if tr["price"] > last_price else -1 if tr["price"] < last_price else last_side
                )
            if tr["price"] != last_price:
                last_price = tr["price"]
            last_side = side or last_side
            if tr["ts"] > end - 1:
                n += 1
                if tr["unreported"]:
                    unrep += tr["size"]
                elif side > 0:
                    buy += tr["size"]
                elif side < 0:
                    sell += tr["size"]
            t_next = next(trades, None)
        while q_next is not None and q_next["ts"] <= end:
            updates += take_quote(end)
        flow.append((buy, sell))
        row: dict = {"ts": end, "ny": datetime.fromtimestamp(end, NY).strftime("%H:%M:%S")}
        if last is not None:
            bid, ask, bs, az = last["bid"], last["ask"], last["bid_size"], last["ask_size"]
            mid = (bid + ask) / 2
            micro = (bid * az + ask * bs) / (bs + az)
            row.update(
                mid=mid,
                spread_bp=(ask - bid) / mid * 1e4,
                bid_size=bs,
                ask_size=az,
                l1_imb=(bs - az) / (bs + az),
                micro_bp=(micro - mid) / mid * 1e4,
                quote_age_s=round(end - last["ts"], 3),
            )
        row.update(
            quote_updates=updates, buy_vol=buy, sell_vol=sell, unreported_vol=unrep, prints=n
        )
        for w in FLOW_WINDOWS:
            b = sum(x[0] for x in flow[-w:])
            s = sum(x[1] for x in flow[-w:])
            row[f"flow_imb_{w}"] = (b - s) / (b + s) if b + s else None
        rows.append(row)
    mids = [r.get("mid") for r in rows]
    for k, r in enumerate(rows):
        for b in BACK:
            r[f"ret_{b}"] = _bp(r.get("mid"), mids[k - b]) if k >= b else None
        for h in FORWARD:
            r[f"fwd_{h}"] = _bp(mids[k + h], r.get("mid")) if k + h < len(rows) else None
    return rows


def write(rows: list[dict], path: str) -> None:
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r[k]) for k in FIELDS})


def _corr(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 30:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return sxy / (sx * sy) if sx and sy else None


def summary(rows: list[dict]) -> str:
    fresh = sum(1 for r in rows if r.get("quote_age_s") is not None and r["quote_age_s"] <= 1)
    lines = [
        f"{len(rows)} seconds, {fresh / len(rows):.1%} with a quote from the last second"
        if rows
        else "no rows"
    ]
    for f in FEATURES:
        if f == "mid":
            continue
        cells = []
        for lab in ("fwd_5", "fwd_30"):
            pairs = [
                (r[f], r[lab]) for r in rows if r.get(f) is not None and r.get(lab) is not None
            ]
            c = _corr([p[0] for p in pairs], [p[1] for p in pairs])
            cells.append("  n/a " if c is None else f"{c:+.3f}")
        lines.append(f"  {f:<15} corr with fwd_5 {cells[0]}  fwd_30 {cells[1]}")
    return "\n".join(lines)


def run(day, symbols, out_dir: str, root: str = T.TICK_DIR) -> str:
    os.makedirs(out_dir, exist_ok=True)
    report = []
    for sym in symbols:
        rows = features(day, sym, root)
        path = os.path.join(out_dir, f"{day}_{sym}.csv")
        write(rows, path)
        report.append(f"{day} {sym} -> {path}: {summary(rows)}")
    return "\n".join(report)
