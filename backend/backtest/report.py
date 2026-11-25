"""Backtest statistics from the simulated broker's round trips."""

import math
from collections import defaultdict
from datetime import datetime
from statistics import median

from app.core.market_calendar import NY


def _day(stamp: str) -> str:
    return str(datetime.fromisoformat(stamp).astimezone(NY).date())


def summarize(trades: list[dict], open_rows: list[dict] | None = None) -> dict:
    """Headline numbers for closed ``trades`` (``broker.trip_row`` dicts).
    Positions still open at the end are reported separately (``open_pnl``)
    and not counted as trades. All P&L is after commissions."""
    open_rows = open_rows or []
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    net = sum(pnls)

    by_day: dict[str, float] = defaultdict(float)
    for t in sorted(trades, key=lambda t: t["exit_time"]):
        by_day[_day(t["exit_time"])] += t["pnl"]
    daily = list(by_day.values())

    equity = peak = drawdown = 0.0
    for t in sorted(trades, key=lambda t: t["exit_time"]):
        equity += t["pnl"]
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)

    sharpe = None
    if len(daily) >= 2:
        mean = sum(daily) / len(daily)
        var = sum((d - mean) ** 2 for d in daily) / (len(daily) - 1)
        sharpe = round(mean / math.sqrt(var) * math.sqrt(252), 2) if var > 0 else None

    def side(name: str) -> dict:
        rows = [t["pnl"] for t in trades if t["side"] == name]
        return {"trades": len(rows), "pnl": round(sum(rows), 2)}

    exits: dict[str, dict] = {}
    for t in trades:
        e = exits.setdefault(t["exit_type"], {"trades": 0, "pnl": 0.0})
        e["trades"] += 1
        e["pnl"] = round(e["pnl"] + t["pnl"], 2)

    gross_loss = -sum(losses)
    fees = sum(t["fees"] for t in trades)
    notional = sum(float(t.get("shares") or 0) * float(t.get("entry_price") or 0) for t in trades)
    sizes: dict[str, list[float]] = defaultdict(list)
    for t in trades:
        if t.get("shares"):
            sizes[t["symbol"]].append(float(t["shares"]))
    thin = {s: median(n) for s, n in sorted(sizes.items()) if median(n) < THIN_SHARES}
    return {
        "trades": len(trades),
        "win_rate": round(len(wins) / len(trades), 3) if trades else None,
        "net_pnl": round(net, 2),
        "fees": round(fees, 2),
        # What the signal made before commissions, and both per dollar traded:
        # a small edge lost to the $1 minimum looks different from no edge.
        "gross_pnl": round(net + fees, 2),
        "avg_notional": round(notional / len(trades), 2) if trades else None,
        "gross_bps": round((net + fees) / notional * 1e4, 2) if notional else None,
        "fee_bps": round(fees / notional * 1e4, 2) if notional else None,
        # Symbols bought a few whole shares at a time: sizes, fees and spreads
        # are distorted (often a split-adjusted price: see data.py).
        "thin_symbols": thin,
        "avg_trade": round(net / len(trades), 2) if trades else None,
        "avg_win": round(sum(wins) / len(wins), 2) if wins else None,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
        "profit_factor": round(sum(wins) / gross_loss, 2) if gross_loss > 0 else None,
        "max_drawdown": round(drawdown, 2),
        "best_trade": round(max(pnls), 2) if pnls else None,
        "worst_trade": round(min(pnls), 2) if pnls else None,
        "avg_minutes": round(sum(t["minutes"] for t in trades) / len(trades), 1)
        if trades
        else None,
        "days_traded": len(daily),
        "best_day": round(max(daily), 2) if daily else None,
        "worst_day": round(min(daily), 2) if daily else None,
        "sharpe": sharpe,  # annualized, from daily P&L; needs a few weeks to mean anything
        "long": side("long"),
        "short": side("short"),
        "exits": exits,  # by the order type that closed the trade
        "open_positions": len(open_rows),
        "open_pnl": round(sum(t["pnl"] for t in open_rows), 2),
        "daily_pnl": {d: round(v, 2) for d, v in sorted(by_day.items())},
    }


THIN_SHARES = 5


HEADLINE = [
    ("trades", "trades"),
    ("win_rate", "win%"),
    ("net_pnl", "net $"),
    ("avg_trade", "avg $"),
    ("profit_factor", "PF"),
    ("max_drawdown", "maxDD $"),
    ("fees", "fees $"),
    ("sharpe", "sharpe"),
]


def _cell(key: str, value) -> str:
    if value is None:
        return "-"
    if key == "win_rate":
        return f"{value * 100:.0f}%"
    return f"{value:,.2f}" if isinstance(value, float) else str(value)


def format_summary(summary: dict) -> str:
    lines = [f"  {label:<10} {_cell(key, summary[key])}" for key, label in HEADLINE]
    if summary.get("gross_bps") is not None:
        lines.append(
            f"  {'gross':<10} {summary['gross_pnl']:+,.2f} ({summary['gross_bps']:+.1f} bp a trade "
            f"on ${summary['avg_notional']:,.0f}; fees {summary['fee_bps']:.1f} bp)"
        )
    if summary.get("thin_symbols"):
        names = ", ".join(f"{s} {n:g}" for s, n in summary["thin_symbols"].items())
        lines.append(
            f"  WARNING    median shares per trade < {THIN_SHARES}: {names}; sizes, fees and spreads "
            "are distorted (split-adjusted prices? see splits.json in the backtest README)"
        )
    screener = summary.get("screener")
    if screener and screener.get("recorded"):
        lines.append(
            f"  {'screener':<10} recorded lists: {screener['recorded']} read, "
            f"{screener['gaps']} empty, {screener['priced']} of {screener['listed']} names had bars"
        )
    if screener and screener.get("fixed"):
        lines.append(
            f"  WARNING    top trade rate: {screener['fixed']} list(s) came from the day's fixed "
            "names, not the real screener (no TOP_TRADE_RATE recording for that day)"
        )
    lines.append(
        f"  {'long/short':<10} {summary['long']['trades']} ({summary['long']['pnl']:+.2f}) / "
        f"{summary['short']['trades']} ({summary['short']['pnl']:+.2f})"
    )
    exits = ", ".join(f"{k} {v['trades']} ({v['pnl']:+.2f})" for k, v in summary["exits"].items())
    lines.append(f"  {'exits':<10} {exits or '-'}")
    if summary["open_positions"]:
        lines.append(
            f"  {'still open':<10} {summary['open_positions']} ({summary['open_pnl']:+.2f} "
            "unrealized, not in the numbers above)"
        )
    for day, pnl in summary["daily_pnl"].items():
        lines.append(f"  {day}  {pnl:+10.2f}")
    return "\n".join(lines)


def format_table(rows: list[dict], params: list[str]) -> str:
    """Sweep results: one row per parameter combination."""
    headers = [*params, *(label for _, label in HEADLINE)]
    table = [
        [str(r["params"].get(p, "")) for p in params]
        + [_cell(key, r["summary"][key]) for key, _ in HEADLINE]
        for r in rows
    ]
    widths = [max(len(h), *(len(row[i]) for row in table)) for i, h in enumerate(headers)]
    out = ["  ".join(h.rjust(w) for h, w in zip(headers, widths, strict=True))]
    out += ["  ".join(c.rjust(w) for c, w in zip(row, widths, strict=True)) for row in table]
    return "\n".join(out)
