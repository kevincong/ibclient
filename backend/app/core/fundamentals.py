"""What companies report, as it was known on a day: pure rules, no files and no network.

The source is the SEC's collection of the figures in every company's reports ("company facts"). Each
figure comes with the day it was filed, and that day decides: ``known_on`` uses only what was filed
BEFORE the day asked for, since most reports arrive after the close. A test on past days that used the
quarter's end instead would know results weeks early.

A row is ``(item, tag, unit, start, end, value, filed, form)``: ``start`` is "" for a figure of one day
(cash, shares). A later report that repeats a figure adds no row; one that changes it does.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date

Row = tuple[str, str, str, str, str, float, str, str]

# Our name for a figure, and the names companies file it under, the usual one first.
FLOWS = {
    "revenue": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "RevenuesNetOfInterestExpense",
        "Revenue",  # foreign companies (IFRS)
    ),
    "net_income": ("NetIncomeLoss", "ProfitLoss"),
    "gross_profit": ("GrossProfit",),
    "operating_income": ("OperatingIncomeLoss",),
    "eps": ("EarningsPerShareDiluted",),
    "operating_cash": (
        "NetCashProvidedByUsedInOperatingActivities",
        "CashFlowsFromUsedInOperatingActivities",
    ),
    "capex": ("PaymentsToAcquirePropertyPlantAndEquipment",),
    "stock_sold": ("ProceedsFromIssuanceOfCommonStock",),
    "buybacks": ("PaymentsForRepurchaseOfCommonStock",),
    "dividends": ("PaymentsOfDividendsCommonStock", "PaymentsOfDividends"),
    "shares_diluted": ("WeightedAverageNumberOfDilutedSharesOutstanding",),
}
BALANCES = {
    "cash": (
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        "CashAndCashEquivalents",
    ),
    "assets": ("Assets",),
    "liabilities": ("Liabilities",),
    "equity": (
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        "Equity",
    ),
    "debt": ("LongTermDebt", "LongTermDebtNoncurrent"),
    "shares": ("EntityCommonStockSharesOutstanding",),
}
BOOKS = ("us-gaap", "ifrs-full", "dei")  # the SEC's groups of names
ITEM_OF = {tag: item for group in (FLOWS, BALANCES) for item, tags in group.items() for tag in tags}
ORDER = {
    tag: n for group in (FLOWS, BALANCES) for tags in group.values() for n, tag in enumerate(tags)
}
AVERAGES = {"eps", "shares_diluted"}  # quarters of these don't add up to a year
SHARES_OFF = 10.0  # a share count this many times above or below the average one is a filing error


def rows_of(facts: dict) -> list[Row]:
    """The rows of one company from its file of facts."""
    out: list[Row] = []
    for book in BOOKS:
        for tag, fact in (facts.get(book) or {}).items():
            item = ITEM_OF.get(tag)
            if item is None:
                continue
            for unit, values in (fact.get("units") or {}).items():
                last: dict[tuple[str, str], float] = {}
                for v in sorted(values, key=lambda v: v["filed"]):
                    span = (v.get("start") or "", v["end"])
                    if last.get(span) != v["val"]:
                        last[span] = v["val"]
                        form = v.get("form") or ""
                        out.append((item, tag, unit, *span, float(v["val"]), v["filed"], form))
    return out


def _days(start: str, end: str) -> int:
    return (date.fromisoformat(end) - date.fromisoformat(start)).days


def _quarters_long(start: str, end: str) -> int:
    """1 to 4 for a figure over that many quarters, 0 for any other length."""
    n = _days(start, end)
    for quarters, (low, high) in enumerate(((80, 100), (170, 192), (260, 285), (350, 380)), 1):
        if low <= n <= high:
            return quarters
    return 0


def _single_quarters(rows: Iterable[Row], add_up: bool) -> dict[str, float]:
    """{quarter's end: value}. Cash flow is reported as a running total and the fourth quarter only
    inside the year: such a quarter is one total less the one before it with the same start, or less
    the single quarters it holds."""
    out: dict[str, float] = {}
    totals: dict[tuple[str, int], tuple[str, float]] = {}
    for *_, start, end, value, _filed, _form in rows:  # oldest filing first: a correction replaces
        quarters = _quarters_long(start, end) if start else 0
        if quarters == 1:
            out[end] = value
        if quarters:
            totals[start, quarters] = (end, value)
    if add_up:
        for (start, quarters), (end, value) in totals.items():
            if end in out or quarters == 1:
                continue
            before = totals.get((start, quarters - 1))
            single = [v for e, v in out.items() if start < e < end]
            if before:
                out[end] = value - before[1]
            elif len(single) == quarters - 1:
                out[end] = value - sum(single)
    return out


def _by_tag(rows: Sequence[Row]) -> list[list[Row]]:
    """The rows of one item apart by the name they were filed under: the one with the latest figure
    first (companies change names over the years), the usual name where two are equally recent."""
    tags: dict[str, list[Row]] = {}
    for r in rows:
        tags.setdefault(r[1], []).append(r)
    newest = {t: max(r[4] for r in rr) for t, rr in tags.items()}
    order = sorted(tags, key=lambda t: ORDER[t])
    order.sort(key=lambda t: newest[t], reverse=True)
    return [tags[t] for t in order]


def _money(rows: Sequence[Row]) -> list[Row]:
    """One currency only: foreign companies give some figures in dollars too, often for one year. The
    one with the latest figure; where two are equally recent the one with more of them."""
    units: dict[str, list[Row]] = {}
    for r in rows:
        units.setdefault(r[2], []).append(r)
    return max(units.values(), key=lambda rr: (max(r[4] for r in rr), len(rr)), default=[])


def _year_before(series: dict[str, float], end: str) -> float | None:
    return next((v for e, v in series.items() if 353 <= _days(e, end) <= 377), None)


def _last_four(series: dict[str, float], end: str) -> float | None:
    """The four quarters up to ``end``; None when one of them is missing."""
    values = [v for e, v in series.items() if 0 <= _days(e, end) <= 290]
    return sum(values) if len(values) == 4 else None


def _last_year(rows: dict[str, list[Row]]) -> tuple[str | None, dict[str, float | None]]:
    """The last business year's figures of a company that reports no quarters, and the day it ended."""
    years = {
        i: {r[4]: r[5] for r in rr if r[3] and _quarters_long(r[3], r[4]) == 4}
        for i, rr in rows.items()
    }
    end = max((e for y in years.values() for e in y), default=None)
    return end, {item: y.get(end) if end else None for item, y in years.items()}


def _growth(now: float | None, before: float | None) -> float | None:
    """None without a positive base: growth from zero or from a loss means nothing."""
    return None if now is None or before is None or before <= 0 else now / before - 1


def known_on(rows: Iterable[Row], day: str, history: int = 4) -> dict | None:
    """What was known before ``day`` (YYYY-MM-DD) opened; None when nothing had been filed.

    ``latest`` is the last reported quarter, ``year_ago`` the same quarter a year before, ``four_quarters``
    the sum of the last four (the last business year where a company reports no quarters; both up to
    ``four_quarters_end``), ``balance`` the last balance sheet, ``quarters`` the last ``history``
    quarters, newest first. A figure a company doesn't report is None."""
    seen: dict[str, list[Row]] = {}
    for r in sorted(rows, key=lambda r: r[6]):
        if r[6] < day:
            seen.setdefault(r[0], []).append(r)
    if not seen:
        return None

    flows: dict[str, dict[str, float]] = {}
    for item in FLOWS:
        series: dict[str, float] = {}
        for rr in _by_tag(_money(seen.get(item, []))):
            series = _single_quarters(rr, item not in AVERAGES) | series
        flows[item] = series
    ends = sorted({e for i in ("revenue", "net_income") for e in flows[i]}, reverse=True)
    end = ends[0] if ends else None

    balance: dict[str, float | None] = {}
    for item in BALANCES:
        ordered = _by_tag(_money(seen.get(item, [])))
        # The latest day; of two figures for it the later filing.
        last = max(ordered[0], key=lambda r: (r[4], r[6])) if ordered else None
        balance[item] = last[5] if last else None
    average = max(flows["shares_diluted"].items(), default=(None, None))[1]
    shares = balance["shares"]
    if shares and average and not 1 / SHARES_OFF < shares / average < SHARES_OFF:
        balance["shares"] = None

    at = {item: series.get(end) if end else None for item, series in flows.items()}
    before = {item: _year_before(series, end) if end else None for item, series in flows.items()}
    totals = [item for item in FLOWS if item not in AVERAGES]
    year_end: str | None
    year: dict[str, float | None]
    if end:
        year_end, year = end, {item: _last_four(flows[item], end) for item in totals}
    else:  # many foreign companies give the SEC their yearly figures only
        year_end, year = _last_year({item: _money(seen.get(item, [])) for item in totals})
    newest = max((r for rr in seen.values() for r in rr), key=lambda r: r[6])
    money = {r[2] for i in ("revenue", "net_income", "assets") for r in _money(seen.get(i, []))}
    return {
        "as_of": day,
        "quarter_end": end,
        "quarter_age_days": _days(end, day) if end else None,
        "last_filed": newest[6],
        "last_form": newest[7],
        "currency": min(money) if len(money) == 1 else None,
        "latest": at,
        "year_ago": before,
        "four_quarters": year,
        "four_quarters_end": year_end,
        "balance": balance,
        "growth": {
            "revenue": _growth(at.get("revenue"), before.get("revenue")),
            "net_income": _growth(at.get("net_income"), before.get("net_income")),
            "shares_diluted": _growth(at.get("shares_diluted"), before.get("shares_diluted")),
        },
        "quarters": [
            {"end": e, **{item: series.get(e) for item, series in flows.items()}}
            for e in ends[:history]
        ],
    }
