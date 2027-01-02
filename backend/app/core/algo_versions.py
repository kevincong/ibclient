"""Each algo's versions: the first trading day (New York) each set of trading rules ran, and what it was.

A new version means the entry, exit, size or choice of stocks changed; a fix or a log line doesn't.
Add the line in the change that alters the rules. A trade belongs to the version running on the day it
was entered, and an algo is judged on its current version's trades only. The order tag stays
``algo:<key>``: the algos find their own orders by it.

A private algo lists its own in its registry entry (backend/algo/private/registry.json):
``"versions": [["2027-01-05", "what changed"], ...]``, oldest first.
"""

from datetime import date

from app.core.private_algos import REGISTRY

VERSIONS: dict[str, list[tuple[str, str]]] = {
    "top_trade_rate": [
        ("2026-11-24", "order-book entries, long and short"),
        ("2026-11-27", "break-even stops cover all costs"),
        ("2026-11-30", "a short still under break-even is closed after 10 min"),
        ("2026-12-02", "depth lines follow each scan's best-ranked names"),
        ("2026-12-09", "a short's stop becomes a trail at the all-cost line"),
        ("2026-12-14", "no shorts under the short sale restriction"),
        ("2026-12-16", "X5 exit ladder"),
        ("2026-12-28", "buys only"),
        ("2026-12-31", "pullback to VWAP on good companies, stop and trail"),
    ],
    "orb": [
        ("2026-11-24", "opening-range breakout"),
        ("2026-11-27", "break-even stops cover all costs"),
        ("2026-12-28", "nine symbols"),
    ],
    "vwap_reversion": [
        ("2026-11-24", "buys dips below VWAP"),
        ("2026-12-28", "breakout with VWAP, long and short"),
    ],
    "gap_continuation": [
        ("2026-11-24", "largest gaps, long and short"),
        ("2026-12-15", "exit in the closing auction"),
        ("2026-12-16", "no leveraged or inverse ETFs"),
        ("2026-12-28", "shorts only, stop 3 ATR"),
    ],
    "news_sentiment": [
        ("2026-11-24", "headline score, trailing stop"),
        ("2026-12-29", "buys 15 min after a headline naming the company"),
        ("2026-12-30", "holds results winners three days"),
    ],
    "soxl_soxs": [
        ("2026-11-24", "EMA / momentum switch between SOXL and SOXS"),
        ("2026-11-27", "disaster stop at IB"),
        ("2026-12-07", "the switch ignores the night session"),
        ("2026-12-28", "SOXL overnight after a falling day"),
    ],
    "order_flow_imbalance": [
        ("2026-11-24", "Level 2 scalper"),
        ("2026-12-07", "a frozen book is skipped"),
        ("2026-12-28", "turn-day rule on SOXX"),
    ],
    "pairs_stat_arb": [
        ("2026-11-24", "two ETF pairs"),
        ("2026-11-30", "plus stocks against their sector ETF"),
        ("2026-12-29", "no ETF pairs; stocks open only with VIX 20 or more"),
    ],
    "rsi_pullback": [("2026-11-24", "six ETFs"), ("2026-12-28", "34 ETFs, at most 10 held")],
    "etf_dual_momentum": [
        ("2026-11-24", "12-month score, 0.5% margin"),
        ("2026-11-27", "2 / 6 / 12-month score, 1% margin"),
    ],
    "low_close_rebound": [("2026-12-28", "the night after a low close")],
    "month_end_treasury": [("2026-12-22", "month-end Treasury drift")],
    "option_regime": [
        ("2026-11-24", "any strategy the regime suggests"),
        ("2026-12-01", "spreads narrowed along the listed strikes"),
        ("2026-12-29", "bull call spreads only"),
    ],
}


def history_problem(history) -> str | None:
    """What is wrong with a registry entry's ``versions``, None when it is [["2027-01-05", "what"], ...]
    with the oldest first (the last one is the version running now)."""
    if not isinstance(history, list):
        return "not a list"
    since = ""
    for v in history:
        if not (isinstance(v, list) and len(v) == 2 and all(isinstance(x, str) for x in v)):
            return f'{v!r} is not ["YYYY-MM-DD", "what changed"]'
        try:
            valid = date.fromisoformat(v[0]).isoformat() == v[0]
        except ValueError:
            valid = False
        if not valid:
            return f"{v[0]!r} is not a YYYY-MM-DD date"
        if v[0] < since:
            return f"{v[0]} comes after {since}: oldest first"
        since = v[0]
    return None


def private_versions(entries: list[dict]) -> dict[str, list[tuple[str, str]]]:
    """The private entries' histories; a malformed one is left out."""
    return {
        e["key"]: [(since, what) for since, what in e["versions"]]
        for e in entries
        if e.get("versions") and not history_problem(e["versions"])
    }


VERSIONS |= private_versions(
    REGISTRY.entries
)  # a private algo's own history replaces the shipped one


def current(algo: str) -> tuple[int, str, str]:
    """(number, since, what) of the version running now; (1, "", "") for an algo with no history."""
    history = VERSIONS.get(algo)
    return (len(history), *history[-1]) if history else (1, "", "")
