"""IB's charged commissions vs the fee model (``app.core.orders.costs``), order by order.

``python -m backtest fees [DAY] [--plan tiered]`` reads a saved day of executions
(``backtest/data/executions/DAY.json``, stock only) and compares each order's charged
commission with ``costs.order_cost`` under the plan. The output covers:

- the day's totals, the median error and the orders within 1 cent;
- the error by liquidity class (every fill of the order added / removed / was routed, mixed,
  or unknown), by price (under $2.50, where venues charge more), by session (RTH / EXT /
  OVERNIGHT at the order's first fill, from ``market_calendar``: venues and their fees
  differ outside regular hours) and by owner (``orderRef``);
- the worst orders.

On tiered it also backs out the venue fee per share that IB applied to the single-class
orders: ``(charged - commission - clearing - SEC fee) / shares``. The model assumes
+$0.003 taking and -$0.0015 adding. Orders where the 1% cap or the zero floor binds are
left out of that estimate.

The fills in ``excluded.json`` (e2e tests, fee probes) are reported on their own, after the
day's orders.
"""

import json
import os
import statistics

from app.core.market_calendar import NY, session
from app.core.orders import costs
from backtest.performance.reconcile import _when
from backtest.performance.scorecard import EXECUTIONS_DIR, load_excluded

CHEAP = 2.50  # venues charge more below this price; the model doesn't
NEAR = 0.011  # "within 1 cent"


def _orders(fills: list[dict]) -> dict:
    out: dict = {}
    for f in fills:
        if f.get("secType", "STK") != "STK" or f.get("commission") is None:
            continue
        out.setdefault(f.get("permId") or f.get("orderId"), []).append(f)
    return out


def _klass(fs: list[dict]) -> str:
    kinds = {f.get("liquidity") or "unknown" for f in fs}
    return kinds.pop() if len(kinds) == 1 else "mixed"


def _session(fs: list[dict]) -> str:
    times = [f["time"] for f in fs if f.get("time")]
    return session(min(_when(t) for t in times).astimezone(NY)) if times else "unknown"


def order_rows(fills: list[dict], plan: str) -> list[dict]:
    """One row per stock order: charged, modelled, the error and how to group it."""
    rows = []
    for key, fs in _orders(fills).items():
        sh = sum(abs(float(f["shares"])) for f in fs)
        value = sum(abs(float(f["shares"])) * float(f.get("price") or 0) for f in fs)
        sold = sum(
            abs(float(f["shares"])) * float(f.get("price") or 0)
            for f in fs
            if f.get("side") == "SLD"
        )
        charged = sum(float(f["commission"]) for f in fs)
        model = costs.order_cost(fs, plan)
        price = value / sh if sh else 0.0
        venue = None
        klass = _klass(fs)
        if plan == "tiered" and klass in ("add", "remove", "routed") and sh and price:
            base = max(costs.TIERED_MIN, costs.TIERED_PER_SHARE * sh)
            if base < costs.FEE_MAX_PCT * value and charged > 0:  # cap and floor don't bind
                rest = charged - base - costs.CLEARING_PER_SHARE * sh - costs.SEC_FEE_RATE * sold
                venue = rest / sh
        rows.append(
            {
                "order": key,
                "symbol": fs[0].get("symbol", "?"),
                "owner": fs[0].get("orderRef") or "manual",
                "shares": sh,
                "price": price,
                "liquidity": klass,
                "session": _session(fs),
                "charged": charged,
                "model": model,
                "error": charged - model,
                "venue_per_share": venue,
                "exec_ids": [str(f.get("execId")) for f in fs],
            }
        )
    return rows


def _summary(rows: list[dict]) -> str:
    if not rows:
        return "0 orders"
    charged = sum(r["charged"] for r in rows)
    model = sum(r["model"] for r in rows)
    errs = [abs(r["error"]) for r in rows]
    off = f" ({(charged - model) / charged:+.0%})" if charged else ""
    return (
        f"{len(rows)} orders: charged ${charged:.2f}, modelled ${model:.2f}{off}; "
        f"median |error| ${statistics.median(errs):.3f}, {sum(e < NEAR for e in errs)} within 1 cent"
    )


def _grouped(rows: list[dict], key, title: str) -> list[str]:
    groups: dict = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    return [f"  {title} {g}: {_summary(rs)}" for g, rs in sorted(groups.items())]


def report(fills: list[dict], plan: str, excluded: dict[str, str] | None = None) -> str:
    excluded = excluded or {}
    rows = order_rows(fills, plan)
    if not rows:
        return f"fees ({plan}): no stock orders with commissions"
    test = [r for r in rows if any(e in excluded for e in r["exec_ids"])]
    day = [r for r in rows if r not in test]
    lines = [f"fees vs the {plan} model: {_summary(day)}"]
    lines += _grouped(day, lambda r: r["liquidity"], "liquidity")
    lines += _grouped(
        day, lambda r: f"< ${CHEAP:.2f}" if r["price"] < CHEAP else f">= ${CHEAP:.2f}", "price"
    )
    lines += _grouped(day, lambda r: r["session"], "session")
    lines += _grouped(day, lambda r: r["owner"], "owner")
    if plan == "tiered":
        for k, assumed in (
            ("remove", costs.REMOVE_PER_SHARE),
            ("add", -costs.ADD_REBATE_PER_SHARE),
            ("routed", costs.REMOVE_PER_SHARE),
        ):
            v = [
                r["venue_per_share"]
                for r in day + test
                if r["liquidity"] == k and r["venue_per_share"] is not None
            ]
            if v:
                lines.append(
                    f"  venue fee per share, {k}: median {statistics.median(v):+.5f} on {len(v)} "
                    f"orders (model {assumed:+.4f})"
                )
    lines.append("  worst orders:")
    for r in sorted(day, key=lambda r: -abs(r["error"]))[:5]:
        lines.append(_row(r))
    if test:
        lines.append(f"excluded (e2e / probe) orders: {_summary(test)}")
        lines += [_row(r) for r in test]
    return "\n".join(lines)


def _row(r: dict) -> str:
    return (
        f"    {r['symbol']:<6} {r['shares']:>6g} sh @ {r['price']:.2f} {r['liquidity']:<7} "
        f"{r['owner']:<24} charged {r['charged']:.4f} model {r['model']:.4f} "
        f"error {r['error']:+.4f}"
    )


def load_day(day: str | None, folder: str = EXECUTIONS_DIR) -> tuple[str, list[dict]]:
    """(the day, its saved executions); the latest saved day when ``day`` is None."""
    if day is None:
        days = sorted(f[:-5] for f in os.listdir(folder) if f.endswith(".json") and f[:4].isdigit())
        if not days:
            raise SystemExit(f"no saved executions in {folder}")
        day = days[-1]
    path = os.path.join(folder, f"{day}.json")
    if not os.path.exists(path):
        raise SystemExit(f"no saved executions for {day} ({path})")
    with open(path) as f:
        data = json.load(f)
    return day, data if isinstance(data, list) else []


def main(day: str | None, plan: str | None, folder: str = EXECUTIONS_DIR) -> str:
    day, fills = load_day(day, folder)
    return f"{day}\n" + report(fills, plan or costs.PLAN, load_excluded(folder))
