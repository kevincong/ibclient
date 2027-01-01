"""research/ (the public part) and scripts/simulate_tick_day.py still run.

The judges of open hypotheses live in the git-ignored research/private/ with their own tests
(`pytest research/private/tests`); here: the shared helpers, the registry checker, and the full-day
simulation, which must pass all its checks."""

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("numpy")
ROOT = Path(__file__).resolve().parents[3]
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


def test_explore_signals_finds_its_data_from_any_folder_and_fails_loudly_without_it(tmp_path):
    # it used to override its absolute data path with a cwd-relative "backtest/data": run from the
    # repo root (as documented) it read nothing and printed "no signals", which looks like a result
    text = (JUDGES / "explore_signals.py").read_text()
    assert '\nDATA = "backtest/data"' not in text
    r = run(JUDGES / "explore_signals.py", "--data", tmp_path, cwd=tmp_path)
    assert r.returncode != 0 and "no book recordings under" in r.stderr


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


def test_a_row_may_list_several_scripts_and_each_must_exist(tmp_path):
    reg = _registry()
    judges = tmp_path / "judges"
    judges.mkdir()
    for name in ("a_judge.py", "b_judge.py"):
        (judges / name).write_text("")
    path = tmp_path / "REGISTRY.md"

    def problems(script: str) -> list[str]:
        head = "| " + " | ".join(reg.COLUMNS) + " |\n|" + "---|" * 9 + "\n"
        row = f"| R1 | 2026-11-28 | q | d | 1 | yes | FAIL | e | {script} |\n"
        path.write_text(f"<!-- registry:start -->\n{head}{row}<!-- registry:end -->\n")
        return [p for p in reg.check(str(path), str(judges)) if "judges/" in p]

    assert problems("judges/a_judge.py, judges/b_judge.py") == []
    assert problems("judges/a_judge.py") == ["judges/b_judge.py is not listed in any row"]
    assert problems("judges/a_judge.py, judges/b_judge.py, judges/c.py") == [
        "R1: script judges/c.py does not exist"
    ]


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


def _multiplicity():
    import importlib.util

    spec = importlib.util.spec_from_file_location("multiplicity", JUDGES / "multiplicity.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_t_quantile_matches_the_tables():
    m = _multiplicity()
    assert m.t_quantile(0.975, 5) == pytest.approx(2.5706, abs=1e-3)
    assert m.t_quantile(0.95, 10) == pytest.approx(1.8125, abs=1e-3)
    assert m.t_quantile(0.995, 30) == pytest.approx(2.7500, abs=1e-3)
    assert m.t_quantile(0.975, None) == pytest.approx(1.9600, abs=1e-3)
    assert m.t_cdf(0.0, 7) == pytest.approx(0.5) and m.t_cdf(-1.5, 7) == pytest.approx(
        1 - m.t_cdf(1.5, 7)
    )


def test_the_bar_rises_with_the_variants_spent_and_with_few_units():
    """One variant keeps the 2.0 every judge used; 20 need about 2.8; ~2,000 (the 60-day set) about
    4.1; and a t on 5 daily means (df 4) needs far more than the normal's."""
    m = _multiplicity()
    assert m.t_bar(1) == 2.0
    assert m.t_bar(20) == pytest.approx(2.807, abs=1e-3)
    assert m.t_bar(2000) == pytest.approx(4.056, abs=1e-3)
    assert m.t_bar(20, df=4) == pytest.approx(5.598, abs=1e-2)
    assert m.t_bar(0) == m.t_bar(1)


def _variants_md(rows: str) -> str:
    return (
        "<!-- variants:start -->\n| Dataset | Variants so far | Count |\n|---|---|---|\n"
        + rows
        + "<!-- variants:end -->\n"
    )


def test_variants_add_the_local_table_to_the_public_one(tmp_path):
    m = _multiplicity()
    pub, priv = tmp_path / "pub.md", tmp_path / "priv.md"
    pub.write_text(_variants_md("| dset | about 20 | 20 |\n| other | 3 | 3 |\n"))
    priv.write_text(_variants_md("| dset | private looks | 15 |\n| mine | 4 | 4 |\n"))
    assert m.variants("dset", str(pub), str(priv)) == 35
    assert m.variants("mine", str(pub), str(priv)) == 4
    assert m.variants("dset", str(pub), str(tmp_path / "none.md")) == 20  # a clone: public only
    with pytest.raises(KeyError):
        m.variants("unknown", str(pub), str(priv))
    bad = tmp_path / "bad.md"
    bad.write_text(_variants_md("| dset | many | many |\n| dset | 2 | 2 |\n"))
    problems = m.table_problems(str(bad))
    assert any("not a whole number" in p for p in problems)
    assert any("listed twice" in p for p in problems)


def test_a_judge_counts_its_own_registered_variants_once(monkeypatch):
    """12-14 R68: a 2-variant test on a new dataset, registered (table count 2), got N 4 and bar 2.31
    from bar(): its own variants counted twice. A judge runs after registration, so N = the table's
    count (the README's rule: every variant the table counts, its own included); a draft asks
    bar_new (table + own); a test missing from the table is refused, not given a lower bar."""
    m = _multiplicity()
    table = {"new set": 2, "old set": 7, "unadded": 1}
    monkeypatch.setattr(m, "variants", lambda d: table[d])
    assert m.bar("new set", own=2, df=51) == (2, m.t_bar(2, 51))
    assert m.t_bar(2, 51) == pytest.approx(2.008, abs=1e-3)
    assert m.bar("old set", own=2)[0] == 7
    assert m.bar_new("old set", own=2)[0] == 9 and m.bar_new(None, own=2)[0] == 2
    with pytest.raises(ValueError, match="add the test's variants"):
        m.bar("unadded", own=3)
    assert "(2 variants on new set, df 51)" in m.evidence(2.5, "new set", 2, 51)


def test_a_pass_must_clear_the_bar_for_every_variant_its_dataset_has_seen(tmp_path):
    reg, m = _registry(), _multiplicity()
    judges = tmp_path / "judges"
    judges.mkdir()
    head = "<!-- registry:start -->\n| " + " | ".join(reg.COLUMNS) + " |\n|" + "---|" * 9 + "\n"
    table = _variants_md("| judgeset | 19 seen | 19 |\n")

    def problems(evidence: str) -> list[str]:
        path = tmp_path / "REGISTRY.md"
        row = f"| R1 | 2026-12-08 | q | judgeset | 1 | yes | PASS | {evidence} | none |\n"
        path.write_text(head + row + "<!-- registry:end -->\n\n" + table)
        return reg.check(str(path), str(judges))

    bar20 = m.t_bar(20)
    assert problems(f"t 3.10 >= bar {bar20:.2f} (20 variants on judgeset)") == []
    assert any("needs 't <t> >= bar" in p for p in problems("t 3.1, looks good"))
    assert any(
        "under the bar" in p
        for p in problems(f"t 2.50 >= bar {bar20:.2f} (20 variants on judgeset)")
    )
    assert any("should be" in p for p in problems("t 3.10 >= bar 2.00 (20 variants on judgeset)"))
    assert any("has seen 19" in p for p in problems("t 2.10 >= bar 2.00 (1 variants on judgeset)"))
    assert any(
        "not in the variants table" in p
        for p in problems(f"t 3.10 >= bar {bar20:.2f} (20 variants on elsewhere)")
    )
    bar_df = m.t_bar(20, df=4)
    assert problems(f"t 6.00 >= bar {bar_df:.2f} (20 variants on judgeset, df 4)") == []
    table = _variants_md(
        "| judgeset | 19 seen | nineteen |\n"
    )  # the checker validates the table too
    assert any("not a whole number" in p for p in problems("t 9.00 >= bar 2.00 (1 variants on x)"))
    assert any(
        "under the bar" in p
        for p in problems(f"t 3.10 >= bar {bar_df:.2f} (20 variants on judgeset, df 4)")
    )


def test_correlated_variants_count_as_fewer_independent_tries():
    """20 copies of one signal are 1 try, 20 independent signals 20 (also on 12 days, where chance
    correlation alone would undercount them), two blocks of 10 copies about 2, 20 neighbours (one
    signal + small noise) a few; too few days or never-changing variants keep their raw count."""
    import numpy as np

    m = _multiplicity()
    rng = np.random.default_rng(1)
    z = rng.normal(size=(250, 1))
    assert m.effective_variants(np.repeat(z, 20, axis=1)) == 1
    for rows in (12, 60, 250):
        assert m.effective_variants(rng.normal(size=(rows, 20))) >= 19, rows
    blocks = np.hstack([np.repeat(rng.normal(size=(250, 1)), 10, axis=1) for _ in range(2)])
    assert 2 <= m.effective_variants(blocks) <= 3
    assert m.effective_variants(z + 0.1 * rng.normal(size=(250, 20))) <= 4
    few = np.repeat(rng.normal(size=(m.MIN_ROWS - 1, 1)), 20, axis=1)
    assert m.effective_variants(few) == 20  # copies, but too few days to tell
    flat = np.hstack([np.zeros((250, 3)), np.repeat(z, 5, axis=1)])
    assert m.effective_variants(flat) == 4  # 3 alone + 1 for the 5 copies
    gappy = np.repeat(z, 6, axis=1)
    gappy[::7, 2] = np.nan  # rows with a gap are dropped, not the variant
    assert m.effective_variants(gappy) == 1


def test_a_pass_may_count_its_own_variants_effectively(tmp_path, monkeypatch):
    reg, m = _registry(), _multiplicity()
    judges = tmp_path / "judges"
    judges.mkdir()
    head = "<!-- registry:start -->\n| " + " | ".join(reg.COLUMNS) + " |\n|" + "---|" * 9 + "\n"
    table = _variants_md("| judgeset | 19 seen | 19 |\n")

    def problems(evidence: str) -> list[str]:
        path = tmp_path / "REGISTRY.md"
        row = f"| R1 | 2026-12-08 | q | judgeset | 1 | yes | PASS | {evidence} | none |\n"
        path.write_text(head + row + "<!-- registry:end -->\n\n" + table)
        return reg.check(str(path), str(judges))

    b = m.t_bar(22)  # 19 seen + 3 effective of the test's 20
    assert problems(f"t 3.00 >= bar {b:.2f} (22 variants on judgeset, own 3 effective of 20)") == []
    assert any(
        "must be between" in p
        for p in problems(
            f"t 3.00 >= bar {b:.2f} (22 variants on judgeset, own 30 effective of 20)"
        )
    )
    assert any(
        "must be between" in p
        for p in problems(f"t 3.00 >= bar {b:.2f} (22 variants on judgeset, own 0 effective of 20)")
    )
    # registered, the table holds the test's own 3 effective: 19 + 3 (counted once)
    monkeypatch.setattr(m, "variants", lambda dataset: {"judgeset": 22}[dataset])
    text = m.evidence(3.0, "judgeset", own=3, df=None, raw=20)
    assert text == f"t 3.00 >= bar {b:.2f} (22 variants on judgeset, own 3 effective of 20)"
    assert m.pass_problems("R1", text, {"judgeset": 22}) == []


def test_the_effective_cli_reads_a_results_csv(tmp_path):
    rows = ["a,b,c"] + [f"{i % 5},{i % 5},{(i * 7) % 11}" for i in range(40)]
    (tmp_path / "res.csv").write_text("\n".join(rows) + "\n")
    out = run(JUDGES / "multiplicity.py", "effective", tmp_path / "res.csv").stdout
    assert "3 variants, 2 effective (40 rows)" in out


def test_the_bar_cli_prints_the_evidence_a_pass_needs():
    out = run(JUDGES / "multiplicity.py", "top trade rate journal 11-24..12-04", "2", "6").stdout
    assert (
        "a PASS needs t >=" in out
        and "variants on top trade rate journal 11-24..12-04, df 6)" in out
    )
    listing = run(JUDGES / "multiplicity.py").stdout
    assert "60-day 1-min set" in listing and "next bar t" in listing


def test_local_rows_are_matched_by_public_stubs(tmp_path):
    reg = _registry()
    head = "<!-- registry:start -->\n| " + " | ".join(reg.COLUMNS) + " |\n|" + "---|" * 9 + "\n"
    end = "<!-- registry:end -->\n"
    stub = "| R2 | 2026-11-29 | - | - | - | yes | OPEN | pre-registered before its data | none |\n"
    full = "| R2 | 2026-11-29 | the idea | data | 6 | yes | OPEN | rule | judges/x_judge.py |\n"
    pub, loc = tmp_path / "REGISTRY.md", tmp_path / "local" / "REGISTRY.md"
    (tmp_path / "judges").mkdir()
    (tmp_path / "local" / "judges").mkdir(parents=True)
    (tmp_path / "local" / "judges" / "x_judge.py").write_text("")
    pub.write_text(head + stub + end)
    assert reg.check(str(pub)) == []  # a stub is a valid public row
    assert reg.check_private(str(pub), str(loc)) == []  # no local registry (a clone): fine
    loc.write_text(head + full + end)
    assert reg.check_private(str(pub), str(loc)) == []
    pub.write_text(head + end)  # a local row without its public stub breaks the numbering
    assert any("needs a public stub" in p for p in reg.check_private(str(pub), str(loc)))
    pub.write_text(head + full.replace("judges/x_judge.py", "none") + end)
    assert any("in both registries in full" in p for p in reg.check_private(str(pub), str(loc)))


def test_a_public_stub_carries_its_local_rows_verdict(tmp_path):
    """A judged local row whose stub still says OPEN reads as a judge still to come (12-12: 20 stubs had
    stayed OPEN after their judges). A PASS stub is valid: its evidence is checked on the local row."""
    reg = _registry()
    head = "<!-- registry:start -->\n| " + " | ".join(reg.COLUMNS) + " |\n|" + "---|" * 9 + "\n"
    end = "<!-- registry:end -->\n"
    stub = "| R2 | 2026-11-29 | - | - | - | yes | {v} | pre-registered before its data | none |\n"
    full = "| R2 | 2026-11-29 | the idea | data | 6 | yes | {v} | {e} | judges/x_judge.py |\n"
    pub, loc = tmp_path / "REGISTRY.md", tmp_path / "local" / "REGISTRY.md"
    (tmp_path / "judges").mkdir()
    (tmp_path / "local" / "judges").mkdir(parents=True)
    (tmp_path / "local" / "judges" / "x_judge.py").write_text("")
    pub.write_text(head + stub.format(v="OPEN") + end)
    loc.write_text(head + full.format(v="FAIL", e="judge: FAIL") + end)
    assert any(
        "public stub says OPEN, the local row FAIL" in p
        for p in reg.check_private(str(pub), str(loc))
    )
    pub.write_text(head + stub.format(v="FAIL") + end)
    assert reg.check_private(str(pub), str(loc)) == []
    pub.write_text(head + stub.format(v="PASS") + end)
    loc.write_text(head + full.format(v="PASS", e="better than current: +9.57") + end)
    assert reg.check(str(pub)) == []  # the stub holds no evidence: its local row does
    assert reg.check_private(str(pub), str(loc)) == []
    loc.write_text(head + full.format(v="PASS", e="looked good") + end)
    assert any("a PASS needs" in p for p in reg.check_private(str(pub), str(loc)))


def test_a_dataset_name_with_parentheses_is_read_whole():
    """Seven datasets' names hold parentheses (e.g. 'sp500px (point-in-time S&P 500)'): the PASS text
    must name them whole, or a valid PASS reads as an unknown dataset."""
    m = _multiplicity()
    name = "Scan Recorder days (1-min bars of the recorded names)"
    counts = {name: 4, "Scan Recorder days": 1}
    b = m.t_bar(5, df=11)
    text = f"t 3.10 >= bar {b:.2f} (5 variants on {name}, df 11)"
    assert m.pass_problems("R1", text, counts) == []
    plain = f"t 3.10 >= bar {m.t_bar(5):.2f} (5 variants on {name})"
    assert m.pass_problems("R1", plain, counts) == []
    eff = f"t 3.10 >= bar {m.t_bar(6):.2f} (6 variants on {name}, own 2 effective of 9)"
    assert m.pass_problems("R1", eff, counts) == []
    low = f"t 2.00 >= bar {b:.2f} (5 variants on {name}, df 11)"
    assert any("under the bar" in p for p in m.pass_problems("R1", low, counts))
    other = f"t 3.10 >= bar {b:.2f} (5 variants on Elsewhere (x), df 11)"
    assert any("'Elsewhere (x)' is not in" in p for p in m.pass_problems("R1", other, counts))
    for real in m.counts():  # every dataset in the registry's tables round-trips
        n = m.counts()[real] + 1
        text = f"t 99.00 >= bar {m.t_bar(n):.2f} ({n} variants on {real})"
        assert m.pass_problems("R1", text, m.counts()) == [], real


def test_a_change_to_a_running_algo_passes_on_a_positive_margin():
    """Owner's rule 2026-12-11: a change to a running algo passes when it nets more than the shipped
    configuration; the t is reported beside, not decisive. A zero or negative margin is no PASS."""
    m = _multiplicity()
    ok = "better than current: $+0.075 a trade at Tiered (t 0.06 vs bar 2.72 beside)"
    assert m.pass_problems("R46", ok, {}) == []
    assert m.pass_problems("R44", "better than current: +9.57 on the judge days", {}) == []
    for bad in ("better than current: -0.40", "better than current: 0"):
        assert any("not better" in p for p in m.pass_problems("R9", bad, {}))
    assert any(
        "a PASS needs" in p for p in m.pass_problems("R9", "nets more", {})
    )  # no margin stated


def test_a_day_span_is_counted_from_the_recordings_not_trusted(tmp_path):
    """11-24..11-30: 11-26 Thanksgiving and the weekend aren't trading days; 11-24 / 11-25 recorded, 11-27 past and
    not recorded (not counted, named), 11-30 = today, not recorded yet (expected)."""
    from datetime import date

    reg = _registry()
    data = tmp_path / "data"
    for day in ("2026-11-24", "2026-11-25"):
        (data / "scans" / day).mkdir(parents=True)
        (data / "scans" / day / "HOT_BY_VOLUME.parquet").write_text("")
    (data / "ttr_5s" / "2026-11-25").mkdir(parents=True)
    today = date(2026, 11, 30)

    def problems(tag):
        return reg.span_problems(f"text {tag} more", str(data), today)

    assert problems("[days: scans:HOT_BY_VOLUME 2026-11-24..2026-11-30 = 3]") == []
    wrong = problems("[days: scans:HOT_BY_VOLUME 2026-11-24..2026-11-30 = 4]")
    assert (
        len(wrong) == 1
        and "says 4, the data gives 3" in wrong[0]
        and "not recorded: 2026-11-27" in wrong[0]
    )
    assert problems("[days: trading 2026-11-24..2026-11-30 = 4]") == []
    assert problems("[days: trading 2026-11-24..2026-11-30 = 5]") != []
    assert problems("[days: dir:ttr_5s 2026-11-24..2026-11-25 = 1]") == []
    assert problems("[days: scans:OTHER 2026-12-01..2026-12-04 = 4]") == []  # all future: expected
    assert "source must be" in problems("[days: somewhere 2026-11-24..2026-11-25 = 2]")[0]
    # check() reads the spans in a registry's whole text
    path = tmp_path / "REGISTRY.md"
    head = "<!-- registry:start -->\n| " + " | ".join(reg.COLUMNS) + " |\n|" + "---|" * 9 + "\n"
    path.write_text(
        head + "| R1 | 2026-11-28 | q | d | 1 | yes | OPEN | e | none |\n<!-- registry:end -->\n"
        "tune [days: trading 2026-11-24..2026-11-30 = 5]\n"
    )
    assert any("says 5" in p for p in reg.check(str(path), str(tmp_path / "judges"), str(data)))
