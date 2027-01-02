"""scripts/private_check.sh: private algos (their own repository) checked against this checkout."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from app.core import algo_versions

ROOT = Path(__file__).resolve().parents[3]

ALGO = """import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from utils import OwnershipLedger

SHARES = 3


def ledger() -> OwnershipLedger:
    return OwnershipLedger("my_edge")
"""

# passes only when the public fixtures moved the ledgers out of the real folder
TEST = """import os

import my_edge_algo


def test_the_ledger_is_not_the_real_one():
    assert not my_edge_algo.ledger().path.startswith(os.environ["REAL_LOGS"])
"""


def check(folder) -> subprocess.CompletedProcess:
    env = {**os.environ, "PRIVATE_ALGOS": str(folder)}
    env["PYTEST_JOBS"] = "0"  # two tiny tests: no workers of their own
    env["REAL_LOGS"] = str(ROOT / "backend" / "algo" / "logs") + os.sep
    env.pop("COVERAGE_PROCESS_START", None)
    return subprocess.run(
        ["bash", str(ROOT / "scripts" / "private_check.sh")],
        env=env,
        capture_output=True,
        text=True,
    )


def private(folder: Path, script: str = ALGO) -> Path:
    (folder / "tests").mkdir()
    (folder / "my_edge_algo.py").write_text(script)
    (folder / "tests" / "test_edge.py").write_text(TEST)
    (folder / "registry.json").write_text(
        json.dumps([{"key": "my_edge", "script": "my_edge_algo.py"}])
    )
    return folder


def test_without_private_algos_it_does_nothing(tmp_path):
    got = check(tmp_path)
    assert got.returncode == 0 and got.stdout.strip() == "no private algos"


def test_their_tests_run_with_the_public_fixtures(tmp_path):
    got = check(private(tmp_path))
    assert got.returncode == 0, got.stdout + got.stderr
    assert "1 passed" in got.stdout and "tests passed" in got.stdout.splitlines()[-1]


def test_a_broken_script_or_registry_fails(tmp_path):
    private(tmp_path, ALGO + "\nprint(undefined_name)\n")
    assert check(tmp_path).returncode == 1
    (tmp_path / "my_edge_algo.py").write_text(ALGO)
    (tmp_path / "registry.json").write_text(json.dumps([{"key": "gone", "script": "gone_algo.py"}]))
    got = check(tmp_path)
    assert got.returncode == 1 and "no script for ['gone']" in got.stderr


@pytest.mark.parametrize(
    ("history", "says"),
    [
        ([["2027-01-05"]], 'is not ["YYYY-MM-DD"'),
        ([["2027-1-5", "first"]], "not a YYYY-MM-DD date"),
        ([["2027-02-01", "second"], ["2027-01-05", "first"]], "oldest first"),
        ("2027-01-05", "not a list"),
    ],
)
def test_a_malformed_version_history_fails(tmp_path, history, says):
    private(tmp_path)
    entry = {"key": "my_edge", "script": "my_edge_algo.py", "versions": history}
    (tmp_path / "registry.json").write_text(json.dumps([entry]))
    got = check(tmp_path)
    assert got.returncode == 1 and "versions of my_edge" in got.stderr and says in got.stderr


def test_private_algos_carry_their_own_versions():
    entries = [
        {"key": "my_edge", "versions": [["2027-01-05", "first"], ["2027-02-01", "wider stop"]]},
        {"key": "bad", "versions": [["2027-01-05"]]},
        {"key": "none"},
    ]
    got = algo_versions.private_versions(entries)
    assert got == {"my_edge": [("2027-01-05", "first"), ("2027-02-01", "wider stop")]}


# An algo under a shipped key, its own class, and only private ones: what the tests of such a folder see
SEES = """from datetime import date, time

import pytest
from backtest.bars import DataStore
from backtest.performance import scorecard
from backtest.performance.reconcile import EXPECTATIONS
from backtest.sim import runner
from backtest.sources import fetch

from app.core.algo_versions import VERSIONS
from app.services.algos.algo_service import ALGOS


def test_everything_that_knows_the_algos_knows_only_this_one():
    assert [a["key"] for a in ALGOS if a.get("trades", True)] == ["orb"]
    assert ALGOS[0]["script"].endswith("algo/my_edge_algo.py")
    assert any(a["key"] == "book_recorder" for a in ALGOS)
    assert runner.ALGOS == {"orb": ("my_edge_algo", "Edge")} and not runner.MULTI_DAY
    assert VERSIONS["orb"] == [("2027-01-05", "mine")]
    assert EXPECTATIONS["orb"].source == "mine"


def test_results_are_this_algos_only(tmp_path):
    fill = {"symbol": "SPY", "shares": 1.0, "secType": "STK", "commission": 1.0}
    sent = [("orb", "BOT", 10), ("orb", "SLD", 12), ("vwap", "BOT", 9), ("smoke", "BOT", 9)]
    rows = []
    for n, (key, side, price) in enumerate(sent, 1):
        row = {"execId": str(n), "permId": n, "orderId": n, "time": f"2026-12-29T15:0{n}:00+00:00"}
        rows.append(fill | row | {"side": side, "price": price, "orderRef": f"algo:{key}"})
    scorecard.save(str(tmp_path), rows)
    assert [r["algo"] for r in scorecard.build(str(tmp_path), "2026-12-29")] == ["orb"]
    (day,) = scorecard.calendar(str(tmp_path))
    assert (day["trades"], day["net"]) == (1, 0.0)


def test_the_backtester_refuses_a_shipped_algos_switch(tmp_path):
    day = date(2026, 11, 13)
    store = DataStore(str(tmp_path))
    fetch.generate(store, ["SPY"], 2, day, seed=1, say=lambda _: None)
    _, start, end = runner.windows(store, day, day, (time(9, 25), time(9, 30)), False)[0]
    task = {"algo": "orb", "data_dir": store.root, "label": "x", "start": start, "end": end}
    with pytest.raises(ValueError, match="doesn't read ORB_SYMBOLS"):
        runner.run_window(task | {"overrides": {"env.ORB_SYMBOLS": "SPY"}})
"""


def test_a_registry_of_only_private_algos_is_what_everything_sees(tmp_path):
    private(tmp_path, ALGO + "\n\nclass Edge:\n    pass\n")
    (tmp_path / "tests" / "test_sees.py").write_text(SEES)
    (tmp_path / "algo").mkdir()  # a script may be in a subfolder
    (tmp_path / "my_edge_algo.py").rename(tmp_path / "algo" / "my_edge_algo.py")
    entry = {"key": "orb", "script": "algo/my_edge_algo.py", "class": "Edge"}
    entry |= {"backtest": {"multi_day": False}, "versions": [["2027-01-05", "mine"]]}
    entry["expectation"] = {
        "net_per_trade": 1.0,
        "sd_per_trade": 9.0,
        "trades_per_day": [1, 2],
        "max_loss": 50.0,
        "min_trades": 30,
        "source": "mine",
    }
    (tmp_path / "registry.json").write_text(json.dumps({"only": True, "algos": [entry]}))
    got = check(tmp_path)
    assert got.returncode == 0, got.stdout + got.stderr
