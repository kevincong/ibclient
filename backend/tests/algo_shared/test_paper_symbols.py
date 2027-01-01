"""All algos run at once on one paper account, where IB nets shares by symbol:
no two may trade the same one."""

import asyncio
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.services.algos.algo_service import (
    ALGO_DIR,
    ALGOS,
    PAPER_EXCLUDE,
    PAPER_SYMBOLS,
    SHARED_SYMBOLS,
)

# key -> (module, expression for the stocks it can trade)
TRADED = {
    "orb": ("opening_range_breakout_algo", "m.SYMBOLS"),
    "vwap_reversion": ("vwap_reversion_algo", "m.SYMBOLS"),
    "order_flow_imbalance": ("order_flow_imbalance_algo", "m.SYMBOLS"),
    "news_sentiment": ("news_sentiment_algo", "m.SYMBOLS"),
    "soxl_soxs": ("soxl_soxs_momentum_algo", "[m.LONG_SYMBOL, m.SHORT_SYMBOL]"),
    "etf_dual_momentum": ("etf_dual_momentum_algo", "[*m.RISK_SYMBOLS, m.DEFENSIVE_SYMBOL]"),
    "rsi_pullback": ("rsi_pullback_algo", "m.SYMBOLS"),
    "month_end_treasury": ("month_end_treasury_algo", "[m.SYMBOL]"),
    "low_close_rebound": ("low_close_rebound_algo", "m.SYMBOLS"),
    "pairs_stat_arb": (
        "pairs_stat_arb_algo",
        "[s for p in m.PAIRS for s in p] + sorted({*m.RES_UNIVERSE, *m.RES_UNIVERSE.values()})",
    ),
}


def _env(key: str) -> dict:
    return next(a for a in ALGOS if a["key"] == key).get("run_env", {})


def test_no_symbol_belongs_to_two_algos():
    names = [s for symbols in PAPER_SYMBOLS.values() for s in symbols.split(",")]
    assert len(names) == len(set(names))
    assert set(PAPER_EXCLUDE.split(",")) == set(names)


@pytest.mark.parametrize("key", TRADED)
def test_a_dashboard_start_trades_exactly_its_own_symbols(key):
    """What the algo module really trades under its run_env, in a fresh process."""
    module, expr = TRADED[key]
    out = subprocess.run(
        [sys.executable, "-c", f"import {module} as m; print(','.join({expr}))"],
        cwd=ALGO_DIR,
        env={**os.environ, **_env(key)},
        capture_output=True,
        text=True,
        check=True,
    )
    own = PAPER_SYMBOLS[key].split(",") + [s for s in SHARED_SYMBOLS.get(key, "").split(",") if s]
    assert set(out.stdout.split()[-1].split(",")) == set(own)


def test_shared_symbols_are_no_algos_own():
    """Shared with the scanner algos only: a fixed-list algo never meets one."""
    own = {s for symbols in PAPER_SYMBOLS.values() for s in symbols.split(",")}
    for symbols in SHARED_SYMBOLS.values():
        names = symbols.split(",")
        assert len(names) == len(set(names)) == 140 and own.isdisjoint(names)


def test_the_scanner_algos_exclude_every_other_algos_symbols():
    assert _env("top_trade_rate")["TTR_EXCLUDE"] == PAPER_EXCLUDE
    assert _env("gap_continuation")["GAP_EXCLUDE"] == PAPER_EXCLUDE


def test_no_algo_trades_what_the_dashboard_hedges_with():
    """IB nets an account's shares: a manual hedge would offset an algo's own."""
    from app.services.orders.hedge_service import HEDGE_ETFS

    page = (Path(__file__).parents[3] / "frontend/src/lib/insights.js").read_text()
    assert f"HEDGE_ETFS = {list(HEDGE_ETFS)}" in page, "the page and the backend differ"
    traded = {s for symbols in PAPER_SYMBOLS.values() for s in symbols.split(",")}
    assert traded.isdisjoint(HEDGE_ETFS) and "QQQM" in traded


def test_the_three_depth_lines_are_shared():
    """IB allows 3 books: one each for top trade rate, the recorder, order flow."""
    assert _env("top_trade_rate")["TTR_DEPTH_LINES"] == "1"
    assert _env("book_recorder")["REC_DEPTH_LINES"] == "1"
    assert len(PAPER_SYMBOLS["order_flow_imbalance"].split(",")) == 1


def test_top_trade_rate_drops_excluded_scanner_names(monkeypatch):
    ttr = importlib.import_module("top_trade_rate_algo")
    monkeypatch.setattr(ttr, "EXCLUDE", {"NVDA"})
    algo = ttr.TopTradeRateAlgo()

    async def get(path, params=None):
        return {"success": True, "data": {"symbols": ["NVDA", "PLTR", "PLTR"]}}

    monkeypatch.setattr(algo.backend, "get", get)
    assert asyncio.run(algo.fetch_top_trade_rate()) == ["PLTR"]


def test_gap_continuation_never_ranks_an_excluded_name(monkeypatch):
    gap = importlib.import_module("gap_continuation_algo")
    monkeypatch.setattr(gap, "EXCLUDE", {"NVDA"})
    monkeypatch.setattr(gap, "SYMBOLS", ["NVDA", "PLTR"])
    monkeypatch.setattr(gap, "gap_and_atr", lambda daily, today: (-0.05, 1.0))
    algo = gap.GapContinuationAlgo()

    async def history(symbol, *a, **k):
        return []

    monkeypatch.setattr(algo.backend, "history", history)
    assert [c.symbol for c in asyncio.run(algo._candidates())] == ["PLTR"]


def test_the_pairs_residual_default_is_the_pinned_universe():
    """A hand-run pairs algo trades what the dashboard start pins."""
    sys.path.insert(0, ALGO_DIR)
    ps = importlib.import_module("pairs_stat_arb_algo")
    assert _env("pairs_stat_arb")["PAIR_RESIDUAL_UNIVERSE"] == ps.RES_DEFAULT_UNIVERSE


def test_gap_exits_in_the_closing_auction_on_paper():
    """2026-12-12: the closing-auction exit netted more than the 15:55 close in the backtest on the
    recorded scan days (R46): on by default, so a run by hand exits as the paper run does."""
    from algo import gap_continuation_algo as gap

    assert _env("gap_continuation").get("GAP_EXIT_MOC") == "1"
    assert gap.EXIT_MOC is True or __import__("os").environ.get("GAP_EXIT_MOC") == "0"
