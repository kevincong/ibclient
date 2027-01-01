"""The data catalogue: tiers, classification, the backup plan, and that no recorder ships unclassified."""

import os

import pytest
from backtest import datasets
from backtest.datasets import CATALOG, TIERS, backup_plan, classify, report, scan

from app.services.algos.algo_service import ALGOS


def test_every_entry_has_a_known_tier_and_recordings_have_a_destination():
    assert {e.tier for e in CATALOG} <= set(TIERS)
    recordings = [e for e in CATALOG if e.tier == "recording"]
    assert recordings and all(e.s3.startswith("recordings/") for e in recordings)
    assert all(not e.s3 for e in CATALOG if e.tier != "recording")
    assert len({e.s3 for e in recordings}) == len(recordings)  # two recordings never share a key
    assert len({e.path for e in CATALOG}) == len(CATALOG)
    assert all(e.regen for e in CATALOG if e.tier == "market"), (
        "a market set must say how to re-fetch it"
    )


def test_every_data_recorder_is_a_recording_entry():
    """A new recorder can't ship without a backup decision: a recording, unless its
    registry entry says ``backup: False`` (then it must be a ``state`` entry, never synced)."""
    for algo in ALGOS:
        if "records" not in algo:
            continue
        entry = classify(f"backtest/data/{algo['records']['dir']}")
        tier = "recording" if algo["records"].get("backup", True) else "state"
        assert entry is not None and entry.tier == tier, algo["key"]


def test_fills_and_trade_books_are_marked_sensitive():
    for rel in (
        "backtest/data/executions",
        "algo/logs/top_trade_rate_journal.csv",
        "algo/logs/top_trade_rate_journal.csv.bak-20261104",
        "algo/logs/option_regime.trades.json",
    ):
        assert classify(rel).sensitive, rel
    assert not classify("backtest/data/ticks").sensitive


def test_state_and_results_are_not_recordings():
    for rel in (
        "algo/logs/orb.pid",
        "algo/logs/orb_20261124_082236.log",
        "algo/logs/orb.owned.json",
    ):
        assert classify(rel).tier == "state", rel
    assert classify("backtest/results/some_study").tier == "derived"
    assert classify("backtest/results/reconcile_tally.csv").tier == "recording"  # first match wins
    assert classify("backtest/data/ttr_dyn").tier == "market"
    # an intraday Treasury folder is described as what it holds, not as the daily tsy_* sets
    assert "1-min" in classify("backtest/data/tsy_tlt1m").what
    assert "daily" in classify("backtest/data/tsy_raw").what
    assert classify("backtest/data/something_new") is None


@pytest.fixture
def tree(tmp_path):
    for rel in (
        "backtest/data/ticks/2026-11-30/SPY_quotes.csv.gz",
        "backtest/data/executions/2026-11-30.json",
        "backtest/data/ttr_dyn/1min/A.csv",
        "backtest/data/mystery/x.csv",
        "backtest/data/.DS_Store",
        "backtest/results/study/out.txt",
        "algo/logs/top_trade_rate_journal.csv",
        "algo/logs/top_trade_rate_rank.csv",
        "algo/logs/top_trade_rate_shadow.csv",
        "algo/logs/orb.pid",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x" * 10)
    return str(tmp_path)


def test_scan_flags_unclassified_and_skips_dotfiles(tree):
    rows = {r["path"]: r for r in scan(tree)}
    assert rows["backtest/data/mystery"]["entry"] is None
    assert "backtest/data/.DS_Store" not in rows
    assert rows["backtest/data/ticks"]["bytes"] == 10
    text, unknown = report(tree)
    assert unknown == 1 and "UNCLASSIFIED" in text and "backtest/data/mystery" in text
    assert "[sensitive]" in text


def test_backup_plan_lays_the_bucket_out_by_tier(tree):
    plan = dict(backup_plan(tree))
    assert plan["backtest/data/ticks"] == "recordings/data/ticks"
    assert (
        plan["algo/logs/top_trade_rate_rank.csv"] == "recordings/journals/top_trade_rate_rank.csv"
    )
    shadow = "top_trade_rate_shadow.csv"
    assert plan[f"algo/logs/{shadow}"] == f"recordings/journals/{shadow}"
    # sensitive recordings sit under their own top-level prefix, same sub-layout
    assert plan["backtest/data/executions"] == "sensitive/data/executions"
    assert (
        plan["algo/logs/top_trade_rate_journal.csv"]
        == "sensitive/journals/top_trade_rate_journal.csv"
    )
    assert plan["backtest/data/ttr_dyn"] == "market/ttr_dyn.tar.gz"
    assert plan["backtest/results/study"] == "derived/study.tar.gz"
    # state and unclassified items never go
    assert not any(src.startswith("algo/logs/orb") for src in plan)
    assert "backtest/data/mystery" not in plan
    assert all(os.path.exists(os.path.join(tree, src)) for src in plan)
    assert set(dst.split("/")[0] for dst in plan.values()) <= {
        "recordings",
        "sensitive",
        "market",
        "derived",
    }


def test_sensitive_can_be_left_out(tree):
    plan = dict(backup_plan(tree, include_sensitive=False))
    assert not any(dst.startswith("sensitive/") for dst in plan.values())
    assert "backtest/data/ticks" in plan


def test_market_and_derived_get_their_own_prefixes():
    ds = {e.tier: e for e in CATALOG if e.tier in ("market", "derived")}
    assert datasets.s3_prefix(ds["market"], "backtest/data/bars30") == "market/bars30.tar.gz"
    assert datasets.s3_prefix(ds["derived"], "backtest/results/be_ab") == "derived/be_ab.tar.gz"
    glob = classify("algo/logs/top_trade_rate_journal.csv.bak-20261104")
    assert (
        datasets.s3_prefix(glob, "algo/logs/top_trade_rate_journal.csv.bak-20261104")
        == "sensitive/journals/top_trade_rate_journal.csv.bak-20261104"
    )


def test_real_catalogue_module_has_no_duplicate_patterns_hiding_a_tier():
    # an earlier, broader pattern must never shadow a later specific one with another tier
    for i, later in enumerate(CATALOG):
        for earlier in CATALOG[:i]:
            if earlier.tier != later.tier and datasets.fnmatch.fnmatch(later.path, earlier.path):
                pytest.fail(f"{earlier.path} ({earlier.tier}) shadows {later.path} ({later.tier})")


def test_the_sp500_membership_download_is_backed_up_as_market_data():
    from backtest import datasets

    entry = datasets.classify("backtest/data/sp500")
    assert entry is not None and entry.tier == "market" and not entry.sensitive
    assert "SOURCE.txt" in entry.regen


def test_the_long_spy_qqq_minute_history_is_backed_up_as_market_data():
    entry = classify("backtest/data/spyqqq1m")
    assert entry is not None and entry.tier == "market" and not entry.sensitive
    assert "--symbols SPY,QQQ" in entry.regen


def test_the_bought_futures_history_is_its_own_backup_set():
    """Inside futures/ it was packed and uploaded again each time the shadow fetched a day's bars."""
    from backtest.sources import futures_data, futures_vendor

    assert not futures_vendor.VENDOR_DIR.startswith(futures_data.FUTURES_DIR + "/")
    entry = datasets.classify(futures_vendor.VENDOR_DIR)
    assert entry.tier == "market" and "never publish" in entry.what
