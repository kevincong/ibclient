"""research/judges and scripts/simulate_tick_day.py still run: a small synthetic day end to end.

Not about the numbers (the synthetic data has no edge): the judges must find their data, run to the end
and print their pre-registered verdict, and the full-day simulation must pass all its checks."""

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


def test_tick_judges_run_on_synthetic_ticks_and_print_a_verdict(tmp_path):
    out = tmp_path / "syn"
    assert run(JUDGES / "tick_synth.py", out, "3").returncode == 0
    args = ["--dir", out, ",".join(DAYS[:2]), "--", ",".join(DAYS[2:])]
    t = run(JUDGES / "tick_judge.py", *args)
    q = run(JUDGES / "qfill_judge.py", *args)
    assert t.returncode == 0 and "PRE-REGISTERED PICK" in t.stdout, t.stderr[-400:]
    assert q.returncode == 0 and "PRE-REGISTERED PICK" in q.stdout, q.stderr[-400:]
    assert "PASS" in t.stdout or "FAIL" in t.stdout


def test_mm_judge_runs_on_synthetic_ticks_and_finds_no_edge(tmp_path):
    out = tmp_path / "syn"
    assert run(JUDGES / "tick_synth.py", out, "0").returncode == 0
    r = run(JUDGES / "mm_judge.py", "--dir", out, ",".join(DAYS[:2]), "--", ",".join(DAYS[2:]))
    assert r.returncode == 0 and "PRE-REGISTERED PICK" in r.stdout, r.stderr[-400:]
    assert "=> PASS" not in r.stdout  # no edge in the data: it must not pass


def _mm():
    import importlib.util

    sys.path.insert(0, str(JUDGES))
    spec = importlib.util.spec_from_file_location("mm_judge", JUDGES / "mm_judge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _day(mm, bid, ask, bs, asz, prints):
    """A hand-made symbol-day: one quote per second, prints as (second offset, price, size)."""
    np = pytest.importorskip("numpy")
    n = len(bid)
    grid = 1000.0 + np.arange(n, dtype=float)
    t = np.array([[1000.0 + o, px, sz] for o, px, sz in prints]) if prints else np.zeros((0, 3))
    bid, ask = np.array(bid, float), np.array(ask, float)
    mid = (bid + ask) / 2
    return {
        "lot": max(1, round(mm.NOTIONAL / mid[0])),
        "grid": grid,
        "t": t,
        "q": None,
        "qi": None,
        "bid": bid,
        "ask": ask,
        "bs": np.array(bs, float),
        "asz": np.array(asz, float),
        "mid": mid,
        "mp": mid,
        "sigma": np.zeros(n),
        "ti": np.searchsorted(t[:, 0], grid + mm.LAT, side="right") if len(t) else np.zeros(n, int),
    }


def test_mm_lot_is_a_fixed_share_count_so_a_round_trip_leaves_no_stray_shares():
    mm = _mm()
    # buy 1000 shares at $100.00, the price doubles, sell at $200.01: the old per-fill share count
    # sold 500 and left 500 shares unmarked (inventory 0 lots, fake P&L); a fixed lot sells 1000
    P = _day(
        mm,
        [100.00, 199.99, 199.99],
        [100.01, 200.01, 200.01],
        [0, 0, 0],
        [0, 0, 0],
        [(0.5, 99.99, 10), (1.5, 200.02, 10)],
    )
    fills, eq, fees = mm.simulate(P, 0.0, 0.0, 0)
    assert fills == 2 and P["lot"] == 1000
    assert abs(eq[-1] - (1000 * (200.01 - 100.00) - fees)) < 1e-6


def test_mm_behind_the_touch_fills_only_on_a_print_through_it():
    mm = _mm()
    assert mm.ahead(99.99, 100.00, 500, +1) == float("inf")  # bid behind the touch: unknown queue
    assert mm.ahead(100.00, 100.00, 500, +1) == 500  # at the touch: the displayed size
    assert mm.ahead(100.01, 100.00, 500, +1) == 0  # inside the spread: a new level
    assert mm.ahead(100.02, 100.03, 500, -1) == 0 and mm.ahead(100.04, 100.03, 500, -1) == float(
        "inf"
    )


def test_mm_both_sides_may_improve_a_wide_spread():
    mm = _mm()
    # spread 4 ticks, r = mid: the buy posts inside at 100.01 and the sell at 100.03 (before: the buy was
    # capped at the bid while the sell could improve)
    P = _day(
        mm,
        [100.00] * 2,
        [100.04] * 2,
        [500] * 2,
        [500] * 2,
        [(0.5, 100.01, 2000), (0.6, 100.03, 2000)],
    )
    fills, eq, fees = mm.simulate(P, 0.0, 0.0, 0)
    assert fills == 2 and abs(eq[-1] - (1000 * 0.02 - fees)) < 1e-6


def test_index_event_judge_measures_known_moves_and_drops_renames(tmp_path):
    from datetime import date, timedelta

    cal, d = [], date(2014, 11, 3)
    while len(cal) < 80:  # weekdays: the judge takes its calendar from SPY's bars
        if d.weekday() < 5:
            cal.append(d.isoformat())
        d += timedelta(days=1)
    (tmp_path / "1day").mkdir()

    def bars(sym, price):  # price(i) for calendar day i
        rows = ["date,open,high,low,close,volume"]
        rows += [f"{day},1,1,1,{price(i)},1" for i, day in enumerate(cal)]
        (tmp_path / "1day" / f"{sym}.csv").write_text("\n".join(rows) + "\n")

    bars("SPY", lambda i: 100.0)
    bars("XXX", lambda i: 50.0 if i <= 9 else 49.0)  # added (tune): -200 bp vs SPY after day 0
    bars("OLD", lambda i: 30.0)  # OLD -> NEW is a rename: same close on day 0
    bars("NEW", lambda i: 30.0)
    bars("YYY", lambda i: 20.0 if i <= 49 else 20.4)  # added (judge): +200 bp
    bars("BBB", lambda i: 10.0 if i <= 49 else 10.1)  # deleted (judge): +100 bp
    members = tmp_path / "members.csv"
    members.write_text(
        "date,tickers\n"
        f'{cal[5]},"AAA,BBB,OLD"\n'
        f'{cal[10]},"AAA,BBB,NEW,XXX"\n'
        f'{cal[50]},"AAA,NEW,XXX,YYY"\n'
    )
    judge = JUDGES / "index_event_judge.py"
    listed = run(judge, "--list", "--members", members)
    assert listed.stdout.split() == ["BBB", "NEW", "OLD", "SPY", "XXX", "YYY"]
    r = run(judge, "--members", members, "--data", tmp_path)
    out = r.stdout
    assert r.returncode == 0, r.stderr[-400:]
    assert "renames dropped 2" in out
    assert "tune N= 5: dates   1 mean net  +185.0 bp" in out  # short: +200 - 15 cost
    assert "PICK N=5: judge dates 1 events 1 mean net -215.0 bp" in out
    assert "B deletions (long vs SPY): 1 events, priced 1 (100%)" in out
    assert "PRE-REGISTERED VERDICT: A FAIL; B FAIL" in out  # far too few events to pass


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
