"""research/ (the public part) and scripts/simulate_tick_day.py still run.

The judges of open hypotheses live in the git-ignored research/private/ with their own tests
(`pytest research/private/tests`); here: the shared helpers, the registry checker, and the full-day
simulation, which must pass all its checks."""

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("numpy")
ROOT = Path(__file__).resolve().parents[2]
JUDGES = ROOT / "research" / "judges"
DAYS = ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12"]


def run(*args, **kw):
    return subprocess.run([sys.executable, *map(str, args)], capture_output=True, text=True, **kw)


def test_no_script_carries_a_personal_path():
    for f in [*JUDGES.glob("*.py"), ROOT / "scripts" / "simulate_tick_day.py"]:
        text = f.read_text()
        assert "/Users/" not in text and "/home/" not in text, f.name


def test_the_synthetic_tick_generator_writes_whole_cent_quotes_and_prints(tmp_path):
    out = tmp_path / "syn"
    assert run(JUDGES / "tick_synth.py", out, "0").returncode == 0
    for day in DAYS:
        for sym in ("SPY", "QQQ"):
            quotes = (out / day / f"{sym}_quotes.csv").read_text().splitlines()
            assert quotes[0] == "ts,bid,ask,bid_size,ask_size" and len(quotes) > 1000
            bid, ask = (float(x) for x in quotes[1].split(",")[1:3])
            assert round(ask - bid, 2) == 0.01 and abs(bid * 100 - round(bid * 100)) < 1e-6
            assert (out / day / f"{sym}_trades.csv").exists()


def test_the_simulated_trading_day_passes_all_its_checks():
    r = run(ROOT / "scripts" / "simulate_tick_day.py", "--scale", "0.005")
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-400:]
    assert "all checks passed" in r.stdout and "[FAIL]" not in r.stdout
    assert "sandbox deleted" in r.stdout


# --- the experiment registry ---------------------------------------------------------------------


def _registry():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_registry", ROOT / "research" / "check_registry.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_real_registry_is_valid_and_lists_every_judge():
    reg = _registry()
    assert reg.check() == []


def test_the_registry_checker_catches_each_kind_of_mistake(tmp_path):
    reg = _registry()
    judges = tmp_path / "judges"
    judges.mkdir()
    (judges / "a_judge.py").write_text("")
    (judges / "orphan_judge.py").write_text("")
    head = "<!-- registry:start -->\n| " + " | ".join(reg.COLUMNS) + " |\n|" + "---|" * 9 + "\n"
    good = "| R1 | 2026-11-28 | q | d | 1 | yes | FAIL | e | judges/a_judge.py |\n"
    bad = [
        ("| R1 | 2026-11-28 | q | d | 1 | yes | FAIL | e | judges/a_judge.py |\n", "duplicate ID"),
        ("| R2 | 28-11-2026 | q | d | 1 | yes | FAIL | e | none |\n", "not YYYY-MM-DD"),
        ("| R3 | 2026-11-28 | q | d | 1 | yes | MAYBE | e | none |\n", "verdict"),
        ("| R4 | 2026-11-28 | q | d | 1 | sort of | FAIL | e | none |\n", "pre-reg"),
        (
            "| R5 | 2026-11-28 | q | d | 1 | yes | FAIL | e | judges/missing.py |\n",
            "does not exist",
        ),
        ("| R6 | 2026-11-28 | q | d | 1 | yes | FAIL | e | somewhere |\n", "script must be"),
        ("| R7 | 2026-11-28 | q | d | 1 | n/a | PASS | e | none |\n", "needs pre-reg yes or no"),
        ("| R8 | 2026-11-28 | q | d | 1 | yes | FAIL | e |\n", "columns"),
        (
            "| R2 | 2026-11-28 | q | d | 1 | yes | OPEN | e | none |\n| R2 | 2026-11-28 | q | d | 1 | yes | OPEN | e | none |\n",
            "duplicate ID",
        ),
    ]
    for row, expect in bad:
        path = tmp_path / "REGISTRY.md"
        path.write_text(head + good + row + "<!-- registry:end -->\n")
        problems = reg.check(str(path), str(judges))
        assert any(expect in p for p in problems), (expect, problems)
        assert any(
            "orphan_judge.py is not listed" in p for p in problems
        )  # an unlisted judge is flagged
    path.write_text(
        head
        + good
        + "| R2 | 2026-11-28 | q | d | 1 | yes | OPEN | e | judges/orphan_judge.py |\n<!-- registry:end -->\n"
    )
    assert reg.check(str(path), str(judges)) == []


def test_private_rows_are_public_stubs_matched_in_the_private_registry(tmp_path):
    reg = _registry()
    head = "<!-- registry:start -->\n| " + " | ".join(reg.COLUMNS) + " |\n|" + "---|" * 9 + "\n"
    end = "<!-- registry:end -->\n"
    stub = "| R2 | 2026-11-29 | private | private | private | yes | OPEN | e | private |\n"
    full = "| R2 | 2026-11-29 | the idea | data | 6 | yes | OPEN | rule | judges/x_judge.py |\n"
    pub, priv = tmp_path / "REGISTRY.md", tmp_path / "private" / "REGISTRY.md"
    (tmp_path / "judges").mkdir()
    (tmp_path / "private" / "judges").mkdir(parents=True)
    (tmp_path / "private" / "judges" / "x_judge.py").write_text("")
    pub.write_text(head + stub + end)
    assert reg.check(str(pub)) == []  # 'private' is a valid script in public
    assert reg.check_private(str(pub), str(priv)) == []  # no private folder (a clone): fine
    priv.write_text(head + full + end)
    assert reg.check_private(str(pub), str(priv)) == []
    pub.write_text(head + end)  # a private row without its public stub breaks the numbering
    assert any("needs a public stub" in p for p in reg.check_private(str(pub), str(priv)))
    pub.write_text(head + full.replace("judges/x_judge.py", "none") + end)
    assert any("in both registries in full" in p for p in reg.check_private(str(pub), str(priv)))
