"""The private algos' registry (app/core/private_algos.py) and what reads it: the cards, the backtester, the
expectations, the fee probe and the pre-open check."""

import json
import sys

import pytest

from app.core import paths
from app.core.private_algos import Registry, read
from app.services.algos import algo_service as svc

sys.path.insert(0, str(paths.REPO / "scripts"))

EDGE = {"key": "my_edge", "script": "my_edge.py"}
SHIPPED = [
    {"key": "orb", "script": "orb_algo.py"},
    {"key": "pairs", "script": "pairs_algo.py"},
    {"key": "recorder", "script": "tools/recorder.py", "trades": False},
]


def write(folder, content):
    (folder / "registry.json").write_text(
        content if isinstance(content, str) else json.dumps(content)
    )
    return folder


def keys(rows):
    return [a["key"] for a in rows]


def test_without_a_folder_or_a_registry_the_shipped_algos_stay(tmp_path):
    for folder in (None, tmp_path, tmp_path / "missing"):
        found = read(folder)
        assert found == Registry() and found.merge(SHIPPED) == SHIPPED


def test_the_public_tests_see_the_shipped_algos_only():
    """Whatever private ones this checkout has (tests/conftest.py)."""
    assert svc.ALGOS == svc.SHIPPED and paths.PRIVATE_ALGOS is None


def test_a_private_algo_stands_beside_the_shipped_ones_or_takes_one_s_place(tmp_path):
    found = read(write(tmp_path, [EDGE, {"key": "orb", "script": "orb.py"}]))
    merged = found.merge(SHIPPED)
    assert keys(merged) == ["pairs", "recorder", "my_edge", "orb"]
    assert merged[-1]["script"] == "orb.py"


def test_only_leaves_out_every_shipped_algo_that_trades_and_keeps_the_tools(tmp_path):
    found = read(write(tmp_path, {"only": True, "algos": [EDGE]}))
    assert keys(found.merge(SHIPPED)) == ["my_edge", "recorder"] and found.problems == []
    assert keys(read(write(tmp_path, {"algos": [EDGE]})).merge(SHIPPED))[:2] == ["orb", "pairs"]


@pytest.mark.parametrize("content", ["{not json", {"key": "x"}, {"only": True}, "3"])
def test_an_unreadable_registry_hides_the_shipped_algos_and_is_reported(tmp_path, content):
    """A shipped algo started under a private one's key would take over its positions."""
    found = read(write(tmp_path, content))
    assert keys(found.merge(SHIPPED)) == ["recorder"] and len(found.problems) == 1


def test_a_bad_entry_is_left_out_and_reported(tmp_path):
    entries = [{"key": "no_script"}, "not a dict", EDGE, EDGE | {"script": "b.py"}]
    found = read(write(tmp_path, entries))
    assert found.entries == [EDGE] and len(found.problems) == 3
    import preflight

    rows = preflight.check_private(found.problems)
    assert [level for level, _ in rows] == [preflight.FAIL] * 3
    assert rows[2][1] == "private algos: entry 4: my_edge is there twice"


def test_an_entry_gets_defaults_and_its_script_as_seen_from_the_algo_folder(monkeypatch):
    monkeypatch.setattr(paths, "PRIVATE_ALGOS", paths.ALGO / "private")
    (row,) = svc.with_private([], Registry([EDGE]))
    assert row["script"] == "private/my_edge.py"
    assert row["title"] == "My Edge" and row["stage"] == "idea" and row["sessions"] == ["RTH"]


def test_the_backtester_runs_a_private_algo_by_its_class():
    from backtest.sim import runner

    orb = {"key": "orb", "script": "orb.py", "class": "Orb", "backtest": {"multi_day": False}}
    daily = orb | {"key": "mine", "script": "mine.py", "backtest": {"multi_day": True}}
    untested = EDGE | {"class": "Edge"}
    algos, multi_day = runner._with_private(Registry([orb, daily, untested]))
    assert algos["orb"] == ("orb", "Orb") and algos["mine"] == ("mine", "Orb")
    assert "my_edge" not in algos and "pairs_stat_arb" in algos
    assert multi_day == runner.MULTI_DAY | {"mine"}
    algos, multi_day = runner._with_private(Registry([orb, daily], only=True))
    assert set(algos) == {"orb", "mine"} and multi_day == {"mine"}


def test_its_stocks_are_known_to_whoever_must_avoid_or_fetch_them(monkeypatch):
    import fee_probe
    from backtest.performance import reconcile

    entry = {"key": "mine", "symbols": ["AAA", "BBB"]}
    assert fee_probe.algo_symbols([entry]) == {"AAA", "BBB"}
    monkeypatch.setattr(svc, "ALGOS", [entry])
    assert reconcile.pinned_overrides("mine", None) == ([], ["AAA", "BBB"])
