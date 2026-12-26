"""Simulated vs real: one algo's day in the backtester next to its real fills.

``python -m backtest reconcile orb`` re-runs the algo on today's bars (same
overrides it ran with) and lines the simulated round trips up with the real
ones, built from the backend's ``/orders/executions`` (today's fills; IB
keeps no older ones) filtered by the algo's ``orderRef``. It answers whether
the simulator can be trusted for this algo: same trades, same timing, same
prices, and how far the P&L differs.

Each run also records the day's totals in a running tally
(``backtest/results/reconcile_tally.csv``, one row per algo and day; a re-run
replaces the day's row) and each trade, real and simulated side by side, in
``reconcile_trades.csv`` beside it (so fill gaps can be judged over many
days), because a paper forward test is judged on many days, not one, and IB
forgets the fills overnight.
"""

import csv
import hashlib
import json
import math
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from app.core import costs
from app.core.market_calendar import NY

MATCH_SECONDS = 300  # a simulated entry this close to a real one is the same trade


def _when(text: str) -> datetime:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def round_trips(executions: list[dict], order_ref: str) -> tuple[list[dict], list[dict]]:
    """Real round trips from execution rows (FIFO per symbol, longs and
    shorts, partial fills merged per order). Returns (closed, still open).

    Each trade has ``pnl`` / ``fees`` as IB charged them, and ``pnl_fixed`` / ``fees_fixed``
    with every order re-priced at IBKR Pro Fixed (plus the SEC fee on a sale), and
    ``pnl_tiered`` / ``fees_tiered`` at Tiered from each fill's liquidity flag
    (``costs.order_cost``: what the trade nets on a Tiered account, whatever paper billed): the
    expectations were written under Fixed, so the pre-registered checks judge ``pnl_fixed``
    (a fee change, e.g. a move to Tiered, is not an edge change). The paper account bills Fixed
    (every saved day 2026-11-24..12-02), so ``pnl_fixed`` and ``pnl`` agree to the cent."""
    orders: dict = {}
    for e in executions:
        if e.get("orderRef") != order_ref or e.get("secType", "STK") != "STK":
            continue
        key = e.get("orderId") or e.get("permId") or e.get("execId")
        sign = 1 if str(e["side"]).upper() in ("BOT", "BUY") else -1
        o = orders.setdefault(
            key,
            {"symbol": e["symbol"], "sign": sign, "shares": 0.0, "value": 0.0, "fees": 0.0,
             "by_hand": bool(e.get("by_hand")), "fills": []},
        )  # fmt: skip
        o["fills"].append(e)
        shares = float(e["shares"])
        o["shares"] += shares
        o["value"] += shares * float(e["price"])
        o["fees"] += float(e.get("commission") or 0.0)
        o["time"] = min(o.get("time", e["time"]), e["time"], key=_when)
    for o in orders.values():
        o["fixed"] = costs.commission(o["shares"], o["value"] / o["shares"], plan="fixed") + (
            costs.SEC_FEE_RATE * o["value"] if o["sign"] < 0 else 0.0
        )
        # What the order costs on IBKR Pro Tiered, from each fill's liquidity (add / remove /
        # routed), whatever plan the account was billed on: the paper account may bill Fixed
        # while the live one is on Tiered.
        o["tiered"] = costs.order_cost(o["fills"], plan="tiered")
    lots: dict[str, list[dict]] = defaultdict(list)  # open lots per symbol, FIFO
    closed: list[dict] = []
    for o in sorted(orders.values(), key=lambda o: _when(o["time"])):
        price, fee_per_share = o["value"] / o["shares"], o["fees"] / o["shares"]
        fixed_per_share = o["fixed"] / o["shares"]
        tiered_per_share = o["tiered"] / o["shares"]
        left = o["shares"]
        book = lots[o["symbol"]]
        while left > 1e-9 and book and book[0]["sign"] != o["sign"]:
            lot = book[0]
            qty = min(left, lot["shares"])
            side = "long" if lot["sign"] > 0 else "short"
            gross = (price - lot["price"]) * qty * lot["sign"]
            fees = (lot["fee_per_share"] + fee_per_share) * qty
            fixed = (lot["fixed_per_share"] + fixed_per_share) * qty
            tiered = (lot["tiered_per_share"] + tiered_per_share) * qty
            closed.append(
                {
                    "symbol": o["symbol"],
                    "side": side,
                    "shares": qty,
                    "entry_time": lot["time"],
                    "exit_time": o["time"],
                    "entry_price": lot["price"],
                    "exit_price": price,
                    "pnl": round(gross - fees, 2),
                    "fees": round(fees, 2),
                    "pnl_fixed": round(gross - fixed, 2),
                    "fees_fixed": round(fixed, 2),
                    "pnl_tiered": round(gross - tiered, 2),
                    "fees_tiered": round(tiered, 2),
                    "by_hand": o["by_hand"],  # set by scorecard.attribute_hand_closes
                }
            )
            lot["shares"] -= qty
            left -= qty
            if lot["shares"] <= 1e-9:
                book.pop(0)
        if left > 1e-9:
            book.append(
                {
                    "sign": o["sign"],
                    "shares": left,
                    "price": price,
                    "fee_per_share": fee_per_share,
                    "fixed_per_share": fixed_per_share,
                    "tiered_per_share": tiered_per_share,
                    "time": o["time"],
                }
            )
    still_open = [
        {"symbol": s, "side": "long" if lot["sign"] > 0 else "short", "shares": lot["shares"],
         "entry_time": lot["time"], "entry_price": lot["price"]}
        for s, book in lots.items() for lot in book
    ]  # fmt: skip
    return closed, still_open


def match(real: list[dict], sim: list[dict], seconds: float = MATCH_SECONDS) -> list[dict]:
    """Pair real and simulated trades: same symbol and side, entries within
    ``seconds``, nearest first. Unpaired ones come back with the other side None."""
    pairs = sorted(
        (
            (abs((_when(r["entry_time"]) - _when(s["entry_time"])).total_seconds()), i, j)
            for i, r in enumerate(real)
            for j, s in enumerate(sim)
            if r["symbol"] == s["symbol"] and r["side"] == s["side"]
        ),
        key=lambda x: x[0],
    )
    used_r, used_s, rows = set(), set(), []
    for gap, i, j in pairs:
        if gap <= seconds and i not in used_r and j not in used_s:
            used_r.add(i)
            used_s.add(j)
            rows.append({"real": real[i], "sim": sim[j]})
    rows += [{"real": r, "sim": None} for i, r in enumerate(real) if i not in used_r]
    rows += [{"real": None, "sim": s} for j, s in enumerate(sim) if j not in used_s]
    return sorted(rows, key=lambda row: _when((row["real"] or row["sim"])["entry_time"]))


def _real_as_sim(trade: dict, sim_plan: str) -> float:
    """A real trade's P&L under the fees the simulator charged (Fixed, or IB's actual on
    Tiered: the simulator prices Tiered as all-taker, so the real side may look better)."""
    return float(trade.get("pnl_fixed", trade["pnl"])) if sim_plan == "fixed" else trade["pnl"]


def summarize(rows: list[dict], sim_plan: str | None = None) -> dict:
    """``sim_plan``: the commission plan the simulator charged (default the account's,
    ``costs.PLAN``): the sim - real gaps compare like with like."""
    plan = sim_plan or costs.PLAN
    matched = [r for r in rows if r["real"] and r["sim"]]
    real = [r["real"] for r in rows if r["real"]]
    real_pnl = sum(t["pnl"] for t in real)
    sim_pnl = sum(float(r["sim"]["pnl"]) for r in rows if r["sim"])
    return {
        "real_trades": sum(1 for r in rows if r["real"]),
        "sim_trades": sum(1 for r in rows if r["sim"]),
        "matched": len(matched),
        "real_only": sum(1 for r in rows if r["real"] and not r["sim"]),
        "sim_only": sum(1 for r in rows if r["sim"] and not r["real"]),
        "real_pnl": round(real_pnl, 2),
        "sim_pnl": round(sim_pnl, 2),
        "matched_pnl_gap": round(
            sum(float(r["sim"]["pnl"]) - _real_as_sim(r["real"], plan) for r in matched), 2
        ),
        "real_pnl_fixed": round(sum(float(t.get("pnl_fixed", t["pnl"])) for t in real), 2),
        "real_pnl_vs_sim": round(sum(_real_as_sim(t, plan) for t in real), 2),
        "sim_plan": plan,
    }


TALLY_FIELDS = [
    "algo",
    "day",
    "real_trades",
    "sim_trades",
    "matched",
    "real_only",
    "sim_only",
    "real_pnl",
    "sim_pnl",
    "matched_pnl_gap",
    "still_open",
    "overrides",
    "real_pnl_fixed",  # added 2026-11-29: rows before it were all Fixed days (= real_pnl)
    "real_pnl_vs_sim",
    "sim_plan",
]


def read_tally(path: str) -> list[dict]:
    try:
        with open(path, newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def record(path: str, algo: str, day: str, summary: dict, still_open: int, overrides: str) -> None:
    """Put the day's totals in the tally, replacing an earlier run of that day."""
    rows = [r for r in read_tally(path) if (r["algo"], r["day"]) != (algo, day)]
    rows.append(
        {"algo": algo, "day": day, **summary, "still_open": still_open, "overrides": overrides}
    )
    rows.sort(key=lambda r: (r["algo"], r["day"]))
    _write(path, TALLY_FIELDS, rows)


TRADE_FIELDS = (
    ["algo", "day", "symbol", "side"]
    + [
        f"{who}_{what}"
        for who in ("real", "sim")
        for what in ("entry_time", "entry_price", "exit_time", "exit_price", "pnl")
    ]
    + ["sim_quote_at_real_entry"]
)


def trades_path(tally_path: str) -> str:
    """The per-trade file kept beside a tally (reconcile_trades.csv)."""
    return os.path.join(os.path.dirname(os.path.abspath(tally_path)), "reconcile_trades.csv")


def _write(path: str, fields: list[str], rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        writer = csv.DictWriter(f, fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)


def record_trades(path: str, algo: str, day: str, rows: list[dict], quote_at=None) -> None:
    """Put the day's matched rows (real and/or sim side per trade) in the
    per-trade file, replacing an earlier run of that day. A side that didn't
    trade, or hasn't exited, is left blank.

    ``quote_at(symbol, side, when)``: the simulator's touch a market entry
    would pay (ask for a long, bid for a short) at the real entry's second,
    kept as ``sim_quote_at_real_entry`` so :func:`entry_gap_parts` can tell
    a different entry moment from a different fill."""
    kept = [r for r in read_tally(path) if (r["algo"], r["day"]) != (algo, day)]
    for row in rows:
        either = row["real"] or row["sim"]
        out = {"algo": algo, "day": day, "symbol": either["symbol"], "side": either["side"]}
        for who in ("real", "sim"):
            t = row[who] or {}
            for what in ("entry_time", "entry_price", "exit_time", "exit_price", "pnl"):
                value = t.get(what)
                out[f"{who}_{what}"] = "" if value in (None, "") else value
        quote = None
        if quote_at and row["real"] and row["sim"] and row["real"].get("entry_time"):
            quote = quote_at(either["symbol"], either["side"], _when(row["real"]["entry_time"]))
        out["sim_quote_at_real_entry"] = "" if quote is None else round(quote, 4)
        kept.append(out)
    kept.sort(key=lambda r: (r["algo"], r["day"], str(r["real_entry_time"] or r["sim_entry_time"])))
    _write(path, TRADE_FIELDS, kept)


def entry_gaps(path: str, algo: str) -> list[float]:
    """Real minus simulated entry price over matched trades, in % of the
    simulated price, signed so that positive = the real fill was worse."""
    gaps = []
    for r in read_tally(path):
        if r["algo"] != algo or not r["real_entry_price"] or not r["sim_entry_price"]:
            continue
        real, sim = float(r["real_entry_price"]), float(r["sim_entry_price"])
        sign = 1 if r["side"] == "long" else -1
        gaps.append(sign * (real - sim) / sim * 100)
    return gaps


def entry_gap_parts(path: str, algo: str) -> list[tuple[float, float]]:
    """(timing, fill) per matched trade that has ``sim_quote_at_real_entry``,
    in % and signed like :func:`entry_gaps` (they add up to its gap, to first
    order): timing = the sim's own quote at the real entry second vs the sim's
    fill (the two entered at different moments: a signal-timing difference,
    not a fill-model error); fill = the real fill vs that sim quote (what the
    fill model would have to explain)."""
    parts = []
    for r in read_tally(path):
        quote = r.get("sim_quote_at_real_entry")
        if r["algo"] != algo or not quote or not r["real_entry_price"] or not r["sim_entry_price"]:
            continue
        real, sim, q = float(r["real_entry_price"]), float(r["sim_entry_price"]), float(quote)
        sign = 1 if r["side"] == "long" else -1
        parts.append((sign * (q - sim) / sim * 100, sign * (real - q) / q * 100))
    return parts


def _mean_t(values: list[float]) -> str:
    mean = sum(values) / len(values)
    if len(values) < 2:
        return f"{mean:+.3f}%"
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))
    return (
        f"{mean:+.3f}% (t {mean / (sd / math.sqrt(len(values))) if sd > 0 else float('inf'):+.1f})"
    )


def format_gap_parts(parts: list[tuple[float, float]]) -> str:
    if not parts:
        return "entry gap split: no matched trade has the sim quote at the real entry yet"
    return (
        f"entry gap split over {len(parts)} trade(s): timing {_mean_t([p[0] for p in parts])}"
        f" (sim entered at another moment), fill {_mean_t([p[1] for p in parts])}"
        " (real fill vs the sim's quote at the same second: the fill model's share)"
    )


def format_gaps(gaps: list[float]) -> str:
    if not gaps:
        return "entry gap real - sim: no matched trades yet"
    mean = sum(gaps) / len(gaps)
    if len(gaps) < 2:
        return f"entry gap real - sim over 1 matched trade: {mean:+.3f}% (+ = real worse)"
    sd = math.sqrt(sum((g - mean) ** 2 for g in gaps) / (len(gaps) - 1))
    t = mean / (sd / math.sqrt(len(gaps))) if sd > 0 else float("inf")
    return (
        f"entry gap real - sim over {len(gaps)} matched trades: mean {mean:+.3f}% "
        f"(sd {sd:.3f}%, t {t:+.1f}; + = real worse)"
    )


def totals(path: str, algo: str, since: str = "") -> dict:
    """The algo's tally summed over its days (from ``since``, a YYYY-MM-DD, when given)."""
    rows = [r for r in read_tally(path) if r["algo"] == algo and r["day"] >= since]
    out = {"days": len(rows)}
    for key in ("real_trades", "sim_trades", "matched", "real_only", "sim_only"):
        out[key] = sum(int(r[key]) for r in rows)
    for key in ("real_pnl", "sim_pnl", "matched_pnl_gap"):
        out[key] = round(sum(float(r[key]) for r in rows), 2)
    for key in ("real_pnl_fixed", "real_pnl_vs_sim"):  # older rows: Fixed days, = real_pnl
        out[key] = round(sum(float(r.get(key) or r["real_pnl"]) for r in rows), 2)
    return out


def format_totals(t: dict) -> str:
    if not t["days"]:
        return "tally: no days yet"
    return (
        f"tally over {t['days']} day(s): real {t['real_trades']} trades {t['real_pnl']:+.2f} | "
        f"sim {t['sim_trades']} trades {t['sim_pnl']:+.2f} | matched {t['matched']} "
        f"(P&L gap sim-real {t['matched_pnl_gap']:+.2f}), real only {t['real_only']}, "
        f"sim only {t['sim_only']}"
    )


@dataclass(frozen=True)
class Expectation:
    """What a paper forward test is held to, written down from its backtests
    before the paper days are read (the research register keeps the reasoning)."""

    net_per_trade: float  # expected real net P&L per trade, $
    sd_per_trade: float  # its standard deviation, $
    trades_per_day: tuple[float, float]  # (low, high), averaged over min_days
    max_loss: float  # a single real trade losing more than this is a bug check
    min_trades: int  # the mean is judged only from this many real trades
    min_days: int = 5  # trades per day are judged only from this many days
    source: str = ""
    # First day (YYYY-MM-DD) of the configuration this is written for: trades entered and days
    # before it are left out of the checks, so a changed algo starts a new judge set ("" = all).
    since: str = ""
    # ``env_fingerprint`` of the algo's pinned ``run_env`` (app/services/algo_service.ALGOS) this was
    # written for. A test fails when the registry's run_env no longer matches: a new configuration
    # (symbols, universe, a rule switched on) needs a re-set expectation with a new ``since``, or a
    # comment here saying why the old one still holds. ("" = not pinned.)
    run_env: str = ""


def env_fingerprint(run_env: dict | None) -> str:
    """A short stable fingerprint of a pinned run_env (order of the keys ignored)."""
    blob = json.dumps(run_env or {}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:8]


ALL_PAPER = "all algos on paper, 2026-11-24"

EXPECTATIONS = {
    # Re-set 2026-12-26 for the nine symbols it keeps (eleven went to low_close_rebound), before their first
    # day: its rule on their 1-minute bars 2019-21 and 2023-24, 2,217 trades: 1.7 to 2.0 a day, -$1.4 to -$2.0
    # each at Fixed by period, sd $12-13, worst -$19.
    "orb": Expectation(
        -1.8,
        12.2,
        (0.5, 4.0),
        25.0,
        40,
        source="nine symbols, 2019-24",
        since="2026-12-28",
        run_env="cd4e09a3",
    ),
    # Set 2026-11-24 08:22, before any of them traded, when all algos went on
    # paper; from their saved backtests, on other symbols than they trade now.
    # VWAP's trades per day and RSI's loss alarm were added at 10:30, before
    # their first trade.
    # Trades per day re-set 2026-12-01 (user OK; the per-trade and loss lines unchanged): the 5-15 band
    # predates ttr's first paper day and its current design (6 ranked names, 3-min depth turns, ~280 turns a
    # day). The shipped config simulated on the recorded screener days 11-24..12-01: 10 / 16 / 22 / 38 / 18;
    # real 19-34 a day 11-16..12-01. The user expects ttr to trade a lot, more if anything: 10-60 still flags
    # a stuck algo (< 10) or a runaway (> 60, about 2x today's busiest day).
    # run_env 2026-12-22: VGIT, month_end_treasury's, joined the excluded symbols. The band still holds:
    # a Treasury ETF was in 7 rows of 19 days of recorded scans. 2026-12-25: rsi_pullback's 28 new ETFs
    # joined them: 4 of its 811 journaled trades were in one of these. 2026-12-26: 14 stocks of
    # low_close_rebound joined: 14 of the 811.
    # Re-set 2026-12-25, buys only (TTR_SHORTS off): its own 387 long trades of 11-24..12-24, as billed
    # (Fixed): -$1.86 each, sd $9.3, worst -$25, 6-29 a day (mean 17.6).
    "top_trade_rate": Expectation(
        -1.9,
        9.3,
        (8, 35),
        30.0,
        40,
        source="its own long trades, 2026-11-24..12-24",
        since="2026-12-28",
        run_env="93cce6b3",
    ),
    # Re-set 2026-12-25 with the breakout rule at $5,000 a trade: the algo itself in the backtester on
    # IVV / DIA, 506 days 2024-12-18..2026-12-24, at Fixed: 874 trades (1.73 a day), -$1.58 each, sd $19.3,
    # worst -$46. The symbols are the same, so the run_env is too.
    "vwap_reversion": Expectation(
        -1.6,
        19.3,
        (0.5, 4),
        80.0,
        80,
        source="breakout rule on IVV / DIA 2024-12..2026-12",
        since="2026-12-28",
        run_env="a367f337",
    ),
    # Re-set 2026-12-25 for shorts only with a 3-ATR stop, before its first day: 6,065 trades of the 5 largest
    # gap-downs on 1,218 days 2022-02..2026-12 (1-minute bars, 0.2% of costs a round trip, $1,500 each): mean
    # $0.01, sd $85, one in 500 lost over $450. Judged from its first possible day on.
    # run_env: rsi_pullback's new ETFs joined the excluded symbols; only USO was ever on a recorded gap-down list.
    # 2026-12-26: 14 stocks of low_close_rebound joined: 6 rows of the 22 recorded lists.
    "gap_continuation": Expectation(
        0.0,
        85.0,
        (0, 5),
        450.0,
        40,
        source="gap-downs short, 3-ATR stop, 2022-26",
        since="2026-12-28",
        run_env="67fc2150",
    ),
    # Re-set 2026-12-04 for SOXX (#140 moved it off XLF 11-26 without a new expectation, so the
    # check pooled both symbols against XLF's one-day sd: -2.57 over 186 trades, OUTSIDE -2.49..-1.91;
    # with the real sd, $2.98, it was inside). From the SOXX paper trades 11-27..12-04: 125, mean
    # -$2.77 at Fixed, sd $3.00, 10-40 a day, worst -$7.20. Judged on new days only (from 12-07).
    "order_flow_imbalance": Expectation(
        -2.8,
        3.0,
        (0, 40),
        15.0,
        40,
        source="SOXX paper 11-27..12-04",
        since="2026-12-07",
        run_env="589f8283",
    ),
    "news_sentiment": Expectation(
        -2.0, 15.0, (0, 3), 45.0, 20, source=ALL_PAPER, run_env="026ce72e"
    ),
    # Re-set 2026-12-26 for the rule after a falling day, before its first trade: SOXL's 30-minute bars
    # 2019-01..2024-10, days not looked at while the rule was found: 186 trades (0.13 a day), $8.2 each at Fixed,
    # sd $64, worst -$132. A night 20% down, seen four times in 2026, costs $200 on $1,000.
    "soxl_soxs": Expectation(
        8.2,
        64.0,
        (0, 1),
        250.0,
        30,
        source="after a falling day, SOXL 2019-24",
        since="2026-12-28",
        run_env="2e9b22c3",
    ),
    # Trades per day re-set 2026-12-18 (user OK; the per-trade and loss lines unchanged): 0-1 was written
    # 11-24 for the two ETF pairs alone. The residual book (61 stocks vs their sector ETFs, on since 11-26)
    # trades most days: its 20-year backtest (al1) made 562 round trips a year on 90 names, ~1.5 a day
    # scaled to 61; paper 1.6 a day over 18 days to 12-17. 0-4 still flags a runaway.
    "pairs_stat_arb": Expectation(
        -1.5, 30.0, (0, 4), 75.0, 10, source=ALL_PAPER, run_env="651663f7"
    ),
    # Re-set 2026-12-25 for 34 ETFs with at most 10 held (six before): the rule on adjusted daily closes
    # 2020-01..2026-11 at Fixed: 1,330 trades (0.77 a day), mean $3.62, sd $43, one in 200 lost over $205.
    "rsi_pullback": Expectation(
        3.6,
        43.0,
        (0, 3),
        300.0,
        40,
        source="34 ETFs, 10 places, daily closes 2020-26",
        since="2026-12-28",
        run_env="bab59fb4",
    ),
    # Set 2026-12-26, before its first trade: its rule on the 25 stocks' 30-minute bars 2022-01..2026-11 at
    # Fixed: 670 trades on 134 days (0.54 a day, five at once), mean $9.8, sd $69, worst -$252.
    "low_close_rebound": Expectation(
        9.8,
        69.0,
        (0, 5),
        300.0,
        40,
        source="25 stocks, 30-minute bars 2022-26",
        since="2026-12-28",
        run_env="1d686f34",
    ),
    # Set 2026-12-22, before its first trade: VGIT over the month's last 3 sessions, regular-session daily
    # closes 2019-01..2026-11 (95 months): +14.8 bp over T-bills, sd 45 bp, worst -84; $9,000 at Fixed.
    "month_end_treasury": Expectation(
        11.0, 40.0, (0, 1), 150.0, 12, source="VGIT daily closes 2019-2026", run_env="b9df859a"
    ),
}


def _since(exp: Expectation) -> str:
    return f" since {exp.since}" if exp.since else ""


def split_gap(real_n: int, real_pnl: float, sim_n: int, sim_pnl: float) -> tuple[float, float]:
    """The summed sim - real P&L as (trade-count share, per-trade share); the two add up to it.

    A side that trades more loses (or makes) more in total however good the fills are: the count share
    is the difference in trades at the two sides' average net per trade, the rest is the difference in
    net per trade over their average number of trades. A side without trades leaves only a count share."""
    gap = sim_pnl - real_pnl
    if not real_n or not sim_n:
        return gap, 0.0
    count = (sim_n - real_n) * (sim_pnl / sim_n + real_pnl / real_n) / 2
    return count, gap - count


def _gap_reason(real_n: int, real_pnl: float, sim_n: int, sim_pnl: float) -> str:
    """What to look at when the summed gap leaves its noise, by the larger share."""
    count, per_trade = split_gap(real_n, real_pnl, sim_n, sim_pnl)
    look = (
        "check the fill model"
        if abs(per_trade) >= abs(count)
        else "check why the two trade a different number of times, before the fill model"
    )
    return (
        f": {count:+.2f} from the number of trades (real {real_n}, sim {sim_n}), "
        f"{per_trade:+.2f} from the net per trade: {look}"
    )


def check(t: dict, today: list[dict], exp: Expectation) -> list[tuple[str, str]]:
    """The pre-registered checks of a forward test, as (status, line) with
    status OK, OUTSIDE or WAIT (too few trades or days to judge yet).

    ``t`` is the tally's totals, ``today`` the day's closed real trades."""
    out = []
    n = t["real_trades"]
    if not n and exp.since:  # a new judge set that hasn't started: say so, not nothing
        out.append(("WAIT", f"real net per trade: no trades since {exp.since} yet"))
    if n:
        # judged at Fixed fees, as the expectation was written (``round_trips``)
        mean = t.get("real_pnl_fixed", t["real_pnl"]) / n
        actual = t["real_pnl"] / n
        half = 2 * exp.sd_per_trade / math.sqrt(n)
        lo, hi = exp.net_per_trade - half, exp.net_per_trade + half
        status = "WAIT" if n < exp.min_trades else ("OK" if lo <= mean <= hi else "OUTSIDE")
        paid = f" (as charged {actual:+.2f})" if abs(actual - mean) >= 0.005 else ""
        out.append(
            (
                status,
                f"real net per trade at Fixed fees {mean:+.2f}{paid} over {n} trades{_since(exp)}, "
                f"band {lo:+.2f}..{hi:+.2f}"
                + (f" (judged from {exp.min_trades} trades)" if status == "WAIT" else ""),
            )
        )
    days = t["days"]
    if days:
        per_day = n / days
        lo, hi = exp.trades_per_day
        status = "WAIT" if days < exp.min_days else ("OK" if lo <= per_day <= hi else "OUTSIDE")
        out.append(
            (
                status,
                f"real trades per day {per_day:.1f} over {days} day(s){_since(exp)}, band {lo:g}..{hi:g}"
                + (f" (judged from {exp.min_days} days)" if status == "WAIT" else ""),
            )
        )
    both = n + (t["sim_trades"] or 0)
    if both and t["sim_trades"] is not None:  # None: judged without a simulated side
        # sim - real summed over the days: the difference of two sums of
        # independent trades, so its noise grows with the square root of both.
        real_pnl = t.get("real_pnl_vs_sim", t["real_pnl"])
        gap = t["sim_pnl"] - real_pnl
        limit = 2 * exp.sd_per_trade * math.sqrt(both) / math.sqrt(2)
        out.append(
            (
                "OK" if abs(gap) <= limit else "OUTSIDE",
                f"P&L sim - real {gap:+.2f} over {both} trades, noise +/-{limit:.2f}"
                + (
                    ""
                    if abs(gap) <= limit
                    else _gap_reason(n, real_pnl, t["sim_trades"], t["sim_pnl"])
                ),
            )
        )
    worst = min(today, key=lambda r: r["pnl"], default=None)
    if worst is not None:
        bad = worst["pnl"] < -exp.max_loss
        out.append(
            (
                "OUTSIDE" if bad else "OK",
                f"worst real trade today {worst['symbol']} {worst['pnl']:+.2f}, "
                f"limit -{exp.max_loss:g}" + (": check its stop and size" if bad else ""),
            )
        )
    return out


def format_check(algo: str, lines: list[tuple[str, str]]) -> str:
    head = f"expectation ({algo}, {EXPECTATIONS[algo].source}):"
    return "\n".join([head, *(f"  {status:<7} {line}" for status, line in lines)])


def pinned_overrides(algo: str, given: list[str] | None) -> tuple[list[str], list[str]]:
    """The algo's pinned dashboard configuration (``run_env`` in
    ``algo_service.ALGOS``) as ``env.NAME=value`` overrides, for the ones
    ``given`` doesn't set already. Returns (overrides to add, symbols they
    name): a dashboard-started run is re-simulated with what it really ran."""
    from app.services.algo_service import ALGOS

    run_env = next((a.get("run_env", {}) for a in ALGOS if a["key"] == algo), {})
    named = {item.split("=", 1)[0].strip() for item in given or []}
    added, symbols = [], []
    for name, value in run_env.items():
        if f"env.{name}" in named:
            continue
        added.append(f"env.{name}={value}")
        if name.endswith("_SYMBOLS"):
            # PAIR_SYMBOLS names pairs (A:B,C:D)
            items = value.replace(":", ",").split(",")
            symbols += [s.strip().upper() for s in items if s.strip()]
    return added, symbols


def _leg(t: dict | None, key_time: str, key_price: str) -> str:
    if not t or not t.get(key_time) or t.get(key_price) in (None, ""):
        return f"{'-':>8s} {'':>9s}"  # no trade, or still open
    hhmmss = _when(t[key_time]).astimezone(NY).strftime("%H:%M:%S")
    return f"{hhmmss:>8s} {float(t[key_price]):9.2f}"


def _pnl(t: dict | None) -> str:
    return f"{float(t['pnl']):+8.2f}" if t else f"{'-':>8s}"


def format_report(rows: list[dict], still_open: list[dict]) -> str:
    """One line per trade (New York times), then the totals."""
    lines = [
        f"{'symbol':7s} {'side':5s} | {'real in':>8s} {'@':>9s} {'out':>8s} {'@':>9s} "
        f"{'pnl':>8s} | {'sim in':>8s} {'@':>9s} {'out':>8s} {'@':>9s} {'pnl':>8s}",
    ]
    for row in rows:
        r, s = row["real"], row["sim"]
        t = r or s
        lines.append(
            f"{t['symbol']:7s} {t['side']:5s} | {_leg(r, 'entry_time', 'entry_price')} "
            f"{_leg(r, 'exit_time', 'exit_price')} {_pnl(r)} | "
            f"{_leg(s, 'entry_time', 'entry_price')} {_leg(s, 'exit_time', 'exit_price')} {_pnl(s)}"
        )
    s = summarize(rows)
    lines.append(
        f"real {s['real_trades']} trades {s['real_pnl']:+.2f} | sim {s['sim_trades']} trades "
        f"{s['sim_pnl']:+.2f} | matched {s['matched']} (P&L gap sim-real "
        f"{s['matched_pnl_gap']:+.2f}), real only {s['real_only']}, sim only {s['sim_only']}"
    )
    if still_open:
        lines.append(
            "still open (real): "
            + ", ".join(f"{o['symbol']} {o['side']} {o['shares']:g}" for o in still_open)
        )
    return "\n".join(lines)
