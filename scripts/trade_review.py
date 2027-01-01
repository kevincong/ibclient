"""Every closed trade of every algo, and every signal it passed over, with what the stock did around it
(scripts/after_close.sh step 7a2).

Usage: python scripts/trade_review.py DAY            # build DAY's rows and print them with the last days' summary
       python scripts/trade_review.py --summary 20   # only the summary of the last 20 reviewed days

Trades come from the saved fills (``backtest/data/executions``, as the scorecard pairs them), signals from
the "skip" lines of the run logs (read only), prices from 1-minute bars the running backend serves (GET
only). Rows go to ``backtest/data/review/<day>.parquet`` (CSV without pyarrow).

It finds what to look at; it proves nothing. A pattern here is a hypothesis: write the rule down, then test
it on days it was not found on.
"""

import argparse
import csv
import glob
import math
import os
import sys
from collections import defaultdict
from datetime import datetime
from statistics import mean, stdev

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "backend"))

from algo_activity import reason  # noqa: E402
from backtest import columnar  # noqa: E402
from backtest.bars import NY, DataStore  # noqa: E402
from backtest.performance import scorecard  # noqa: E402
from backtest.redact import mask  # noqa: E402
from backtest.sources import fetch  # noqa: E402
from pnl_check import day_lines  # noqa: E402

from app.services.algos.algo_service import ALGOS, parse_line  # noqa: E402

BACKEND = os.path.join(HERE, "..", "backend")
MARKET = "SPY"
AFTER_MIN = 30  # how long after an exit or a passed-over signal the stock is looked at again
BEFORE_MIN = 30
FEW = 30  # a group of fewer rows says nothing
FIELDS = [
    "day",
    "kind",
    "algo",
    "symbol",
    "side",
    "time",
    "hour",
    "exit_time",
    "hold_min",
    "shares",
    "entry",
    "exit",
    "net",
    "fees",
    "gross",
    "mfe",
    "mae",
    "gave_back",
    "market",
    "before_pct",
    "day_pct",
    "after_pct",
    "to_close_pct",
    "stop",
    "reason",
]
TEXT = {"day", "kind", "algo", "symbol", "side", "time", "exit_time", "stop", "reason"}


class Prices:
    """1-minute bars of one symbol: the price as it stood at a moment, and the range over a span."""

    def __init__(self, bars) -> None:
        self.bars = bars

    def at(self, ts: float) -> float | None:
        """The close of the last minute that had ended by ``ts`` (that day's only)."""
        day = datetime.fromtimestamp(ts, NY).date()
        done = [b for b in self.bars if b.ts + 60 <= ts]
        if not done or datetime.fromtimestamp(done[-1].ts, NY).date() != day:
            return None
        return done[-1].close

    def within(self, start: float, end: float) -> list:
        """The minutes that lie wholly inside the span: a part minute may have traded before it began."""
        return [b for b in self.bars if b.ts >= start and b.ts + 60 <= end]

    def session(self, ts: float) -> tuple[float, float] | None:
        """(open, close) of the regular session of ``ts``'s day, as far as the bars go."""
        day = datetime.fromtimestamp(ts, NY).date()
        rth = [
            b
            for b in self.bars
            if (when := datetime.fromtimestamp(b.ts, NY)).date() == day
            and 570 <= when.hour * 60 + when.minute < 960
        ]
        return (rth[0].open, rth[-1].close) if rth else None


def move(sign: int, start: float | None, end: float | None) -> float | None:
    """The move in percent, positive in the trade's favour."""
    return round(sign * (end / start - 1) * 100, 3) if start and end else None


def review_trade(trade: dict, prices: Prices, market: Prices, stop: str) -> dict:
    """One round trip with how far it went for and against it, what led to it and what followed."""
    sign = 1 if trade["side"] == "long" else -1
    start = datetime.fromisoformat(trade["entry_time"]).timestamp()
    end = datetime.fromisoformat(trade["exit_time"]).timestamp()
    entry, out, shares = trade["entry_price"], trade["exit_price"], trade["shares"]
    opened = datetime.fromtimestamp(start, NY)
    gross = sign * (out - entry) * shares
    session = prices.session(start)
    in_session = opened.hour * 60 + opened.minute >= 570
    row = dict(
        kind="trade", symbol=trade["symbol"], side=trade["side"], time=opened.isoformat(),
        hour=opened.hour, exit_time=datetime.fromtimestamp(end, NY).isoformat(),
        hold_min=round((end - start) / 60, 1), shares=shares, entry=entry, exit=out,
        net=trade["pnl"], fees=trade["fees"], gross=round(gross, 2), stop=stop,
        before_pct=move(sign, prices.at(start - BEFORE_MIN * 60), entry),
        day_pct=move(sign, session[0], entry) if session and in_session else None,
        after_pct=move(sign, out, prices.at(end + AFTER_MIN * 60)),
    )  # fmt: skip
    closing = prices.session(end)
    row["to_close_pct"] = move(sign, out, closing[1] if closing else None)
    spy_then, spy_now = market.at(start), market.at(end)
    if (
        spy_then and spy_now
    ):  # the part a stock that moves one for one with the market would have made
        row["market"] = round(sign * (spy_now / spy_then - 1) * entry * shares, 2)
    if prices.at(end) is not None:
        held = prices.within(start, end)
        high = max([entry, out, *(b.high for b in held)])
        low = min([entry, out, *(b.low for b in held)])
        best, worst = (high, low) if sign > 0 else (low, high)
        row["mfe"] = round(sign * (best - entry) * shares, 2)
        row["mae"] = round(sign * (worst - entry) * shares, 2)
        row["gave_back"] = round(row["mfe"] - gross, 2)
    return row


def review_signal(at: datetime, symbol: str, why: str, prices: Prices) -> dict:
    """A signal the algo passed over, and where the stock went: up is positive, whatever side it was."""
    ts = at.timestamp()
    then, closing = prices.at(ts), prices.session(ts)
    return dict(
        kind="passed", symbol=symbol, time=at.isoformat(), hour=at.hour, reason=why,
        after_pct=move(1, then, prices.at(ts + AFTER_MIN * 60)),
        to_close_pct=move(1, then, closing[1] if closing and at.hour < 16 else None),
    )  # fmt: skip


def passed_over(day: str, logs: str) -> list[tuple[str, str, datetime, str]]:
    """(algo, symbol, time, reason) of each "skip" line about a stock, the first of its kind that day."""
    out, seen = [], set()
    for a in ALGOS:
        if not a.get("trades", True) or not a.get("orders", True):
            continue
        for raw in day_lines(a["key"], day, logs):
            row = parse_line(raw)
            if row["kind"] != "skip" or not row["symbol"] or not row["time"]:
                continue
            why = reason(row["text"])
            if (a["key"], row["symbol"], why) in seen:
                continue
            seen.add((a["key"], row["symbol"], why))
            at = datetime.fromisoformat(f"{day}T{row['time'][-8:]}").replace(tzinfo=NY)
            out.append((a["key"], row["symbol"], at, why))
    return out


def stop_of(trade: dict, algo: str, fills: list[dict]) -> str:
    """The stop's order type when a broker stop made the exit, else ""."""
    return next(
        (
            f["stopOrderType"]
            for f in fills
            if f.get("stopOrderType")
            and f.get("symbol") == trade["symbol"]
            and f.get("orderRef") == f"algo:{algo}"
            and f.get("time") == trade["exit_time"]
        ),
        "",
    )


def build(day: str, executions: str, logs: str, store: DataStore, fetch_bars=None) -> list[dict]:
    """``day``'s rows: the trades closed that day and the signals passed over. ``fetch_bars(symbols, days)``
    fills ``store`` first."""
    trades = [
        (algo, t)
        for algo, closed in scorecard.closed_trades(executions).items()
        for t in closed
        if scorecard.ny_day(t["exit_time"]) == day
    ]
    signals = passed_over(day, logs)
    symbols = sorted({t["symbol"] for _, t in trades} | {s for _, s, _, _ in signals})
    if not symbols:
        return []
    if fetch_bars:
        opened = min((scorecard.ny_day(t["entry_time"]) for _, t in trades), default=day)
        span = (datetime.fromisoformat(day) - datetime.fromisoformat(opened)).days
        fetch_bars([*symbols, MARKET], span * 5 // 7 + 1)
    fills = scorecard.load(executions, day)
    market = Prices(store.bars(MARKET))
    rows = [
        dict(
            review_trade(t, Prices(store.bars(t["symbol"])), market, stop_of(t, algo, fills)),
            algo=algo,
        )
        for algo, t in trades
    ]
    rows += [
        dict(review_signal(at, symbol, why, Prices(store.bars(symbol))), algo=algo)
        for algo, symbol, at, why in signals
    ]
    return [{"day": day, **r} for r in rows]


def save(folder: str, day: str, rows: list[dict]) -> None:
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{day}.csv")
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, FIELDS, restval="")
        writer.writeheader()
        writer.writerows({k: "" if v is None else v for k, v in r.items()} for r in rows)
    try:
        columnar.convert(path)
        os.remove(path)
    except ImportError:  # pyarrow is optional: the CSV stays
        pass


def read(folder: str, days: int) -> list[dict]:
    """The rows of the last ``days`` reviewed days, numbers as floats, empty cells left out."""
    names = sorted(
        {os.path.basename(p).rsplit(".", 1)[0] for p in glob.glob(os.path.join(folder, "2*"))}
    )
    rows = []
    for name in names[-days:]:
        for r in columnar.dict_rows(os.path.join(folder, f"{name}.csv"), recording=True):
            rows.append(
                {
                    k: str(v) if k in TEXT else float(v)
                    for k, v in r.items()
                    if v is not None and v != ""
                }
            )
    return rows


def have(rows: list[dict], key: str) -> list[float]:
    return [r[key] for r in rows if isinstance(r.get(key), float) and math.isfinite(r[key])]


def average(rows: list[dict], key: str) -> str:
    values = have(rows, key)
    return f"{mean(values):+.2f}" if values else "-"


def summary(rows: list[dict]) -> str:
    if not rows:
        return "trade review: nothing reviewed yet"
    days = sorted({r["day"] for r in rows})
    out = [f"trade review {days[0]}..{days[-1]} ({len(days)} day(s); USD; net after commissions)"]
    trades = [r for r in rows if r["kind"] == "trade"]
    out.append(
        f"  {'algo':<22}{'trades':>7}{'net':>10}{'fees':>9}{'market':>9}{'gave back':>11}"
        f"{'ahead, lost':>12}{'after %':>9}{'t':>7}"
    )
    for algo in sorted({r["algo"] for r in trades}):
        mine = [r for r in trades if r["algo"] == algo]
        daily = [
            sum(have([r for r in mine if r["day"] == d], "net")) for d in {r["day"] for r in mine}
        ]
        t = "-"
        if len(daily) > 2 and stdev(daily):
            t = f"{mean(daily) / (stdev(daily) / math.sqrt(len(daily))):+.1f}"
        ahead = sum(1 for r in mine if r.get("net", 0) < 0 and r.get("mfe", 0) > r.get("fees", 0))
        out.append(
            f"  {algo:<22}{len(mine):>7}{sum(have(mine, 'net')):>+10.2f}{sum(have(mine, 'fees')):>9.2f}"
            f"{sum(have(mine, 'market')):>+9.2f}{average(mine, 'gave_back'):>11}{ahead:>12}"
            f"{average(mine, 'after_pct'):>9}{t:>7}"
        )
    out.append(
        "  market = what the same money in SPY terms made over each hold; gave back = best open gain less the"
        " gross result, per trade; ahead, lost = was up by more than its fees and ended below zero;"
        f" after % = the move in the trade's favour in the {AFTER_MIN} minutes after the exit (positive: left"
        " early); t = of the daily nets"
    )
    for title, key in (("by hour of entry", "hour"), ("by exit", "stop")):
        groups = defaultdict(list)
        for r in trades:
            label = int(r[key]) if key == "hour" else r.get(key) or "not a stop"
            groups[(r["algo"], label)].append(r)
        shown = {k: v for k, v in groups.items() if len(v) >= FEW}
        out.append(
            f"  {title} (groups of {FEW}+ trades; {len(groups) - len(shown)} smaller left out)"
        )
        for (algo, label), mine in sorted(shown.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
            out.append(
                f"    {algo:<22}{label!s:>10}{len(mine):>6} trades, net {sum(have(mine, 'net')):+9.2f},"
                f" a trade {average(mine, 'net')}"
            )
    groups = defaultdict(list)
    for r in rows:
        if r["kind"] == "passed":
            groups[(r["algo"], r.get("reason", ""))].append(r)
    out.append(f"  passed over (the stock's move afterwards, up = positive; {FEW}+ only)")
    for (algo, why), mine in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        if len(mine) >= FEW:
            out.append(
                f"    {algo:<22}{len(mine):>5}x {why[:60]:<60} {AFTER_MIN} min {average(mine, 'after_pct')}%,"
                f" to close {average(mine, 'to_close_pct')}%"
            )
    out.append(
        "  Leads, not findings: test a rule made from any of these on days it was not found on."
    )
    return "\n".join(out)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("day", nargs="?", help="YYYY-MM-DD to build; without it only the summary")
    parser.add_argument("--summary", type=int, default=20, help="how many reviewed days to sum up")
    data = os.path.join(BACKEND, "backtest", "data")
    parser.add_argument("--executions", default=os.path.join(data, "executions"))
    parser.add_argument("--bars", default=os.path.join(data, "review_bars"))
    parser.add_argument("--out", default=os.path.join(data, "review"))
    parser.add_argument("--logs", default=os.path.join(BACKEND, "algo", "logs"))
    parser.add_argument("--backend", default="http://localhost:8000")
    args = parser.parse_args(argv)
    if args.day:
        store = DataStore(args.bars)

        def fetch_bars(symbols, days):
            end = datetime.fromisoformat(args.day).date()
            fetch.fetch(
                store, args.backend, symbols, days, ext_hours=True, end=end, say=lambda *_: None
            )

        rows = build(args.day, args.executions, args.logs, store, fetch_bars)
        save(args.out, args.day, rows)
        missing = sum(1 for r in rows if r["kind"] == "trade" and r.get("mfe") is None)
        counts = {k: sum(1 for r in rows if r["kind"] == k) for k in ("trade", "passed")}
        print(
            f"{args.day}: {counts['trade']} trades ({missing} without bars), "
            f"{counts['passed']} signals passed over"
        )
    print(mask(summary(read(args.out, args.summary))))


if __name__ == "__main__":
    main()
