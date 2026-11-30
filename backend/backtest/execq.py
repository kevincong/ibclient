"""Execution quality: each order's fills against the quote it was sent into.

``python -m backtest execq [DAY ...]`` reads saved days of executions
(``backtest/data/executions/DAY.json``, stock only) and, for every order whose fills
carry an arrival quote (``arrivalBid`` / ``arrivalAsk``, the bid / ask streaming when
the backend sent it: ``app/core/arrivals.py``), measures its cost against the arrival
mid:

- ``cost_bp`` = signed distance of the order's average fill price from the arrival
  mid, in basis points of the mid: positive = paid (bought above / sold below the mid),
  negative = earned;
- ``cost_hs`` = the same in half-spreads of the arrival quote: 1 = filled at the far
  touch (a plain marketable order), 0 = at the mid, below 0 = inside or better (a
  passive fill), above 1 = beyond the far touch (the book moved, or a sweep);
- ``cost_usd`` = shares x the signed distance, the dollars it cost vs the mid.

Reported for the day(s): how many orders carry an arrival (coverage; an order without
one wasn't preceded by a streaming quote, or was a stop / bracket child), then the
medians and the dollar total by owner (``orderRef``), liquidity (``add`` / ``remove`` /
``routed`` / ``mixed`` from IB's ``lastLiquidity``), session (at the first fill) and arrival
source (``quote``: the NBBO line; ``depth``: the top of an open Level 2 book, which covers only
some venues and can be wider; rows saved before the source existed read as ``quote``).
Arrivals older than ``STALE_S`` seconds are counted, not measured: the line may have
moved since. The fills in ``excluded.json`` (e2e tests, fee probes) are reported on
their own.
"""

import statistics

from .fees import _klass, _session, load_day
from .scorecard import EXECUTIONS_DIR, load_excluded

STALE_S = 5.0


def _side(fs: list[dict]) -> int | None:
    sides = {f.get("side") for f in fs}
    if sides == {"BOT"}:
        return 1
    if sides == {"SLD"}:
        return -1
    return None


def _num(value) -> float | None:
    try:
        v = float(value)
    except TypeError, ValueError:
        return None
    return v if v == v else None


def order_rows(fills: list[dict]) -> list[dict]:
    """One row per stock order: its fills, side, arrival quote and the cost vs its mid."""
    orders: dict = {}
    for f in fills:
        if f.get("secType", "STK") != "STK":
            continue
        orders.setdefault(f.get("permId") or f.get("orderId"), []).append(f)
    rows = []
    for key, fs in orders.items():
        sh = sum(abs(float(f["shares"])) for f in fs)
        price = sum(abs(float(f["shares"])) * float(f["price"]) for f in fs) / sh if sh else 0.0
        with_arrival = next((f for f in fs if _num(f.get("arrivalBid")) is not None), None)
        bid = _num(with_arrival.get("arrivalBid")) if with_arrival else None
        ask = _num(with_arrival.get("arrivalAsk")) if with_arrival else None
        age = _num(with_arrival.get("arrivalAgeS")) if with_arrival else None
        source = (with_arrival.get("arrivalSource") or "quote") if with_arrival else "none"
        side = _side(fs)
        row = {
            "order": key,
            "symbol": fs[0].get("symbol", "?"),
            "owner": fs[0].get("orderRef") or "manual",
            "side": side,
            "shares": sh,
            "price": price,
            "liquidity": _klass(fs),
            "session": _session(fs),
            "bid": bid,
            "ask": ask,
            "age_s": age,
            "source": source,
            "status": "measured",
            "cost_bp": None,
            "cost_hs": None,
            "cost_usd": None,
            "exec_ids": [str(f.get("execId")) for f in fs],
        }
        if bid is None or ask is None or ask < bid or not sh or side is None:
            row["status"] = "no arrival" if bid is None else "unusable"
        elif age is not None and age > STALE_S:
            row["status"] = "stale"
        else:
            mid = (bid + ask) / 2
            dist = side * (price - mid)
            row["cost_bp"] = dist / mid * 1e4
            row["cost_hs"] = dist / ((ask - bid) / 2) if ask > bid else None
            row["cost_usd"] = dist * sh
        rows.append(row)
    return rows


def _median(values: list) -> float | None:
    v = [x for x in values if x is not None]
    return statistics.median(v) if v else None


def _fmt(v: float | None, spec: str) -> str:
    return "n/a" if v is None else format(v, spec)


def _summary(rows: list[dict]) -> str:
    m = [r for r in rows if r["status"] == "measured"]
    if not m:
        return f"{len(rows)} orders, none measured"
    usd = sum(r["cost_usd"] for r in m)
    return (
        f"{len(m)} of {len(rows)} measured: median {_fmt(_median([r['cost_bp'] for r in m]), '+.1f')} bp, "
        f"{_fmt(_median([r['cost_hs'] for r in m]), '+.2f')} half-spreads; ${usd:+.2f} vs the mid"
    )


def _grouped(rows: list[dict], key, title: str) -> list[str]:
    groups: dict = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    return [f"  {title} {g}: {_summary(rs)}" for g, rs in sorted(groups.items())]


def report(fills: list[dict], excluded: dict[str, str] | None = None) -> str:
    excluded = excluded or {}
    rows = order_rows(fills)
    if not rows:
        return "execution quality: no stock orders"
    test = [r for r in rows if any(e in excluded for e in r["exec_ids"])]
    day = [r for r in rows if r not in test]
    counts = {s: sum(r["status"] == s for r in day) for s in ("measured", "no arrival", "stale")}
    lines = [
        f"execution quality vs the arrival mid: {_summary(day)}",
        f"  coverage: {counts['measured']} measured, {counts['no arrival']} without an arrival "
        f"(stops, bracket children, no streaming line, another client), {counts['stale']} with "
        f"an arrival older than {STALE_S:g} s",
    ]
    lines += _grouped(day, lambda r: r["owner"], "owner")
    lines += _grouped(day, lambda r: r["liquidity"], "liquidity")
    lines += _grouped(day, lambda r: r["session"], "session")
    lines += _grouped(day, lambda r: r["source"], "arrival source")
    measured = [r for r in day if r["status"] == "measured"]
    if measured:
        lines.append("  costliest orders:")
        lines += [_row(r) for r in sorted(measured, key=lambda r: -r["cost_usd"])[:5]]
    if test:
        lines.append(f"excluded (e2e / probe) orders: {_summary(test)}")
        lines += [_row(r) for r in test if r["status"] == "measured"]
    return "\n".join(lines)


def _row(r: dict) -> str:
    side = {1: "BUY", -1: "SELL"}.get(r["side"], "?")
    return (
        f"    {r['symbol']:<6} {side:<4} {r['shares']:>6g} sh @ {r['price']:.4f} "
        f"arrival {r['bid']:.4f}/{r['ask']:.4f} {r['liquidity']:<7} {r['owner']:<24} "
        f"{r['cost_bp']:+.1f} bp {_fmt(r['cost_hs'], '+.2f')} hs ${r['cost_usd']:+.2f}"
    )


def main(days: list[str], folder: str = EXECUTIONS_DIR) -> str:
    fills: list[dict] = []
    names = []
    for d in days or [None]:
        name, rows = load_day(d, folder)
        names.append(name)
        fills += rows
    return f"{','.join(names)}\n" + report(fills, load_excluded(folder))
