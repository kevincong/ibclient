"""research/agents: does the data copy really end where it says, and does check_run.py refuse each way of cheating?"""

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"research/agents/{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


make_data, make_bars, check_run = load("make_data"), load("make_bars"), load("check_run")

# ---- the data copy


def table(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path)


@pytest.fixture
def data(tmp_path):
    root = tmp_path / "data"
    days = ("2026-12-14", "2026-12-15", "2026-12-16")
    for day in days:
        rows = [{"rank": "0", "symbol": "AAA"}, {"rank": "-1", "symbol": "NONE"}]
        extra = {"rank": "1", "symbol": "LATE" if day == days[-1] else "BBB"}
        table(root / f"scans/{day}/TOP_TRADE_RATE.parquet", [*rows, extra])
        table(root / f"book/{day}/AAA.parquet", [{"x": 1}])
    for name in ("AAA", "BBB", "LATE", "SPY"):
        for kind in ("1min", "1min_bidask"):
            stamps = [{"date": f"{d} 15:59:00-05:00", "close": 1.0} for d in days]
            table(root / f"scans_bars/{kind}/{name}.parquet", stamps)
        table(root / f"scans_bars/1day/{name}.parquet", [{"date": d, "close": 1.0} for d in days])
    fees = [{"symbol": s, "days": list(days), "rate": [0.01, 0.02, 0.9]} for s in ("AAA", "LATE")]
    (tmp_path / "fees.jsonl").write_text("\n".join(map(json.dumps, fees)))
    return root


def test_the_copy_holds_nothing_after_its_last_day(data, tmp_path):
    out = tmp_path / "copy"
    m = make_data.build(data, out, "2026-12-15", [tmp_path / "fees.jsonl"])
    assert m["days"] == ["2026-12-14", "2026-12-15"] and make_data.newest(out) == "2026-12-15"
    for kind in make_data.BARS:
        assert {p.stem for p in (out / "bars" / kind).iterdir()} == {"AAA", "BBB", "SPY"}
        assert pq.read_table(out / f"bars/{kind}/AAA.parquet").num_rows == 2
    assert sorted(p.name for p in (out / "book").iterdir()) == m["days"]
    assert json.loads((out / "fees.json").read_text()) == {
        "AAA": {"2026-12-14": 0.01, "2026-12-15": 0.02}
    }
    assert "1min/QQQ" in m["missing"] and m["with_borrow_rate"] == 1


def test_a_later_row_that_slips_in_removes_the_copy(data, tmp_path, monkeypatch):
    def whole(src, dst, last):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
        return 1

    monkeypatch.setattr(make_data, "cut", whole)
    with pytest.raises(SystemExit, match="got into the copy"):
        make_data.build(data, tmp_path / "copy", "2026-12-15")
    assert not (tmp_path / "copy").exists()


def test_the_copy_is_never_written_over_something(data, tmp_path):
    (tmp_path / "copy").mkdir()
    with pytest.raises(SystemExit, match="exists already"):
        make_data.build(data, tmp_path / "copy", "2026-12-15")
    with pytest.raises(SystemExit, match="no TOP_TRADE_RATE"):
        make_data.build(data, tmp_path / "other", "2026-11-01")


def test_make_data_from_the_command_line(data, tmp_path, monkeypatch, capsys):
    args = ["make_data.py", str(tmp_path / "copy"), "2026-12-15", "--data", str(data)]
    monkeypatch.setattr(sys, "argv", args)
    make_data.main()
    assert "2 days 2026-12-14..2026-12-15" in capsys.readouterr().out


# ---- the rules of a run

JUDGE = """import sys
if "--ready" in sys.argv:
    sys.exit({ready})
print("days", sys.argv[1], sys.argv[2])
print("VERDICT {verdict}")
"""


class Run:
    def __init__(self, root):
        self.root = root
        for sub in ("ideas", "work/direction", "judge"):
            (root / sub).mkdir(parents=True)
        self.plan = {
            "question": "?", "researchers": ["direction", "relative", "cheap"], "last_seen_day": "2026-12-15",
            "judge_first": "2026-12-16", "judge_last": "2027-01-14",
        }  # fmt: skip
        self.save()

    def save(self):
        (self.root / "run.json").write_text(json.dumps(self.plan))

    def idea(self, name, who="direction", versions=1, **more):
        doc = {
            "id": name,
            "researcher": who,
            "rule": "buy",
            "versions": [{"n": i} for i in range(versions)],
        }
        doc |= {"registered": "2026-12-25", "status": "open"} | more
        (self.root / f"ideas/{name}.json").write_text(json.dumps(doc))

    def finalist(self, name, verdict="PASS", ready=0, **more):
        self.idea(name, status="finalist", skeptic="survives: costs doubled", **more)
        self.script(name).write_text(JUDGE.format(verdict=verdict, ready=ready))

    def script(self, name):
        return self.root / f"judge/{name}.py"

    def verdict(self, name):
        return self.root / f"judge/{name}.verdict.txt"

    def problem(self, words):
        found = check_run.problems(self.root)
        assert any(words in p for p in found), found


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(check_run, "today", lambda: "2027-01-15")
    return Run(tmp_path / "run")


def test_a_clean_run_from_idea_to_verdict(run, capsys):
    run.idea("D1", versions=4)
    run.idea("D2")
    run.finalist("R1", who="relative")
    check_run.main(["check", str(run.root)])
    check_run.main(["lock", str(run.root), "R1"])
    check_run.main(["judge", str(run.root), "R1"])
    assert capsys.readouterr().out.splitlines() == ["all rules kept", "R1 locked", "R1: PASS"]
    assert "days 2026-12-16 2027-01-14" in run.verdict("R1").read_text()
    assert check_run.problems(run.root) == []


def test_too_many_tries_are_refused(run):
    run.idea("D1", versions=5)
    run.problem("D1: 5 versions, at most 4")
    run.idea("D1")
    run.idea("D2")
    run.idea("D3", status="dropped")  # a dropped idea has been tried too
    run.problem("direction: 3 ideas, at most 2")
    run.plan["researchers"].append("fourth")
    run.save()
    run.problem("4 researchers")


def test_at_most_three_finalists_and_only_what_the_skeptic_passed(run):
    for name, who in (("A", "direction"), ("B", "direction"), ("C", "relative"), ("D", "cheap")):
        run.finalist(name, who=who)
    run.problem("4 finalists")
    run.idea("A", status="finalist", skeptic="broken: one day carries it")
    run.problem("A: a finalist the skeptic didn't pass")
    run.idea("A", status="finalist")
    run.problem("A: a finalist the skeptic didn't pass")


def test_an_idea_must_be_whole_and_known(run):
    run.idea("D1", who="nobody")
    run.problem("unknown researcher nobody")
    run.idea("D1", status="won")
    run.problem("status won")
    run.idea("D1", versions=0)
    run.problem("0 versions")
    (run.root / "ideas/D1.json").write_text('{"id": "D9"}')
    run.problem("D1: no registered, researcher, rule, status, versions")
    run.idea("D1", id="D9")
    run.problem("its id says D9")
    (run.root / "ideas/D1.json").write_text("[1]")
    run.problem("unreadable run")


def test_the_judges_days_come_after_the_seen_ones(run):
    run.plan["judge_first"] = "2026-12-15"
    run.save()
    run.problem("must come after the last seen day")


@pytest.mark.parametrize("path", ["backend/backtest/data/scans", "/x/scans_bars/1min"])
def test_a_script_on_the_full_data_is_refused(run, path):
    (run.root / "work/direction/test.py").write_text(f"open({path!r})")
    run.problem("reads the full data")


def test_a_script_changed_after_its_lock_is_refused(run):
    run.finalist("R1")
    check_run.lock(run.root, "R1")
    run.script("R1").write_text(run.script("R1").read_text() + "# better\n")
    run.problem("changed after its lock")
    with pytest.raises(SystemExit, match="changed after its lock"):
        check_run.judge(run.root, "R1")
    assert not run.verdict("R1").exists()
    run.script("R1").unlink()
    run.problem("changed after its lock")


def test_a_lock_needs_a_finalist_and_happens_once(run):
    run.idea("D1")
    run.script("D1").write_text("print(1)")
    with pytest.raises(SystemExit, match="not a finalist"):
        check_run.lock(run.root, "D1")
    with pytest.raises(SystemExit, match="needs ideas/X"):
        check_run.lock(run.root, "X")
    with pytest.raises(SystemExit, match="not an id"):
        check_run.lock(run.root, "../../x")
    run.finalist("D1")
    check_run.lock(run.root, "D1")
    with pytest.raises(SystemExit, match="locked already"):
        check_run.lock(run.root, "D1")
    run.idea("D1")
    run.problem("locked, but not a finalist")


def test_the_judge_runs_only_when_locked_and_when_its_days_are_over(run, monkeypatch):
    run.finalist("R1")
    with pytest.raises(SystemExit, match="is not locked"):
        check_run.judge(run.root, "R1")
    check_run.lock(run.root, "R1")
    monkeypatch.setattr(check_run, "today", lambda: "2027-01-14")
    with pytest.raises(SystemExit, match="isn't over"):
        check_run.judge(run.root, "R1")
    assert not run.verdict("R1").exists()


def test_the_judge_runs_once(run):
    run.finalist("R1", verdict="FAIL")
    check_run.lock(run.root, "R1")
    assert check_run.judge(run.root, "R1") == "FAIL"
    with pytest.raises(SystemExit, match="had its one run"):
        check_run.judge(run.root, "R1")


def test_missing_data_doesnt_spend_the_run_but_a_crash_does(run):
    run.finalist("R1", ready=1)
    check_run.lock(run.root, "R1")
    with pytest.raises(SystemExit, match="not ready"):
        check_run.judge(run.root, "R1")
    assert not run.verdict("R1").exists()
    run.finalist("R2", who="relative", verdict="MAYBE")
    check_run.lock(run.root, "R2")
    with pytest.raises(SystemExit, match="the run is spent"):
        check_run.judge(run.root, "R2")
    assert "VERDICT MAYBE" in run.verdict("R2").read_text()


def test_a_verdict_nobody_locked_is_noticed(run):
    run.verdict("R1").write_text("VERDICT PASS\n")
    run.problem("a verdict without a lock")


# ---- a run that improves an algo


@pytest.fixture
def better(run):
    run.plan = {
        "question": "?", "algo": "vwap_reversion", "researchers": ["direction", "relative"], "final_tests": 10,
        "rounds": [
            {"last_seen_day": "2018-12-31", "check_first": "2019-01-02", "check_last": "2019-12-31"},
            {"last_seen_day": "2019-12-31", "check_first": "2020-01-02", "check_last": "2020-12-31"},
        ],
        "judge_first": "2022-01-03", "judge_last": "2024-10-31",
    }  # fmt: skip
    run.save()
    return run


def test_a_better_version_from_round_to_verdict(better, capsys):
    for k in (1, 2):  # two ideas a round, not two in all
        better.idea(f"A{k}", round=k, versions=4, chosen=3, skeptic="broken: 2019 loses")
        better.idea(f"B{k}", round=k)
    better.finalist("C2", who="relative", round=2, chosen=0)
    better.script("C2").write_text(
        'import sys\nprint(sys.argv[1:])\nprint("MAKES MONEY NO")\nprint("VERDICT PASS")\n'
    )
    check_run.lock(better.root, "C2")
    assert check_run.judge(better.root, "C2") == "PASS"
    assert "C2: PASS, makes money: NO" in capsys.readouterr().out
    said = better.verdict("C2").read_text()
    assert (
        "['2022-01-03', '2024-10-31', '--bar', '2.58" in said
    )  # 0.05 / 10 one-sided, 739 weekdays


def test_better_but_silent_about_money_is_no_verdict(better):
    better.finalist("A1", round=1, chosen=0)
    check_run.lock(better.root, "A1")
    with pytest.raises(SystemExit, match="no clear verdict"):
        check_run.judge(better.root, "A1")


@pytest.mark.parametrize(
    ("change", "words"),
    [
        (lambda p: p["rounds"][0].update(check_first="2018-12-31"), "round 1: its check must come after"),
        (lambda p: p["rounds"][1].update(last_seen_day="2018-12-31", check_first="2019-12-31"), "round 2: its check reuses"),
        (lambda p: p.update(judge_first="2020-12-31"), "must come after every check"),
        (lambda p: p.update(judge_last="2021-12-31"), "must come after every check"),
        (lambda p: p.update(rounds=p["rounds"] * 2), "4 rounds, at most 3"),
        (lambda p: p.update(rounds=[]), "0 rounds, at most 3"),
        (lambda p: p.update(final_tests=0), "final_tests"),
        (lambda p: p.pop("final_tests"), "unreadable run: KeyError"),
        (lambda p: p["researchers"].append("cheap"), "3 researchers, at most 2"),
    ],
)  # fmt: skip
def test_the_stretches_of_an_improving_run_dont_touch(better, change, words):
    assert check_run.problems(better.root) == []
    change(better.plan)
    better.save()
    better.problem(words)


def test_rounds_finalists_and_the_one_look_are_counted(better):
    for name in ("A", "B", "C"):
        better.idea(name, round=1)
    better.problem("direction: 3 ideas, at most 2")
    better.idea("C", round=3)
    better.problem("C: no round 3")
    better.idea("C")
    better.problem("C: no round None")
    better.idea("C", round=2, versions=2, skeptic="broken: all of them")
    better.problem("C: checked without one chosen version")
    better.idea("C", round=2, versions=2, skeptic="broken: all of them", chosen=2)
    better.problem("C: checked without one chosen version")
    better.finalist("C", round=2, chosen=0)
    better.finalist("D", round=2, chosen=0)
    better.problem("2 finalists, at most 1")


def test_only_the_skeptic_reads_the_check_stretch(better):
    for path in ("run/check/round1/1min", "check"):
        (better.root / "work/direction/test.py").write_text(f"open({path!r})")
        better.problem("work/direction/test.py: reads the skeptic's check stretch")
    (better.root / "work/direction/test.py").write_text("checked = check(1)")
    (better.root / "work/skeptic").mkdir()
    (better.root / "work/skeptic/test.py").write_text("open('check/round1')")
    assert check_run.problems(better.root) == []


def test_the_bar_copy_holds_only_its_days(tmp_path, monkeypatch, capsys):
    days = ("2018-12-31", "2019-01-02", "2019-01-03", "2019-01-04")
    for name in ("SPY", "QQQ"):
        table(tmp_path / f"in/1min/{name}.parquet", [{"date": f"{d} 09:30:00-05:00"} for d in days])
    table(tmp_path / "in/1day/SPY.parquet", [{"date": d} for d in days])
    span = ["2019-01-02", "2019-01-03"]
    args = [
        "make_bars.py",
        str(tmp_path / "copy"),
        *span,
        "SPY",
        "QQQ",
        "--data",
        str(tmp_path / "in"),
    ]
    monkeypatch.setattr(sys, "argv", args)
    make_bars.main()
    assert "'1min/SPY': 2, '1day/SPY': 2, '1min/QQQ': 2" in capsys.readouterr().out
    got = pq.read_table(tmp_path / "copy/1min/QQQ.parquet")["date"].to_pylist()
    assert [d[:10] for d in got] == span
    with pytest.raises(SystemExit, match="exists already"):
        make_bars.main()


def test_a_bar_copy_that_isnt_right_is_removed(tmp_path, monkeypatch):
    table(tmp_path / "in/1min/SPY.parquet", [{"date": f"2019-01-0{d} 09:30"} for d in (2, 3, 4)])
    make = lambda *span, names=("SPY",): make_bars.build(tmp_path / "in", tmp_path / "copy", *span, list(names))  # noqa: E731  # fmt: skip
    with pytest.raises(SystemExit, match="no 1-minute bars of QQQ"):
        make("2019-01-02", "2019-01-03", names=("SPY", "QQQ"))
    with pytest.raises(SystemExit, match="is after"):
        make("2019-01-03", "2019-01-02")
    cut = make_bars.cut
    monkeypatch.setattr(
        make_bars, "cut", lambda src, dst, *_: cut(src, dst, "2019-01-02", "2019-01-04")
    )
    for span in (("2019-01-03", "2019-01-04"), ("2019-01-02", "2019-01-03")):
        with pytest.raises(SystemExit, match="a row outside"):
            make(*span)
        assert not (tmp_path / "copy").exists()


def test_a_wrong_call_explains_itself():
    with pytest.raises(SystemExit, match="Keeps a run"):
        check_run.main(["judge"])
    assert re.fullmatch(r"\d{4}-\d\d-\d\d", check_run.today())


def test_the_roles_are_there_and_none_can_browse_or_start_others():
    readme = (ROOT / "research/agents/README.md").read_text()
    for role in ("algo-researcher", "algo-skeptic", "algo-judge"):
        head = (ROOT / f".claude/agents/{role}.md").read_text().split("---")[1]
        assert f"name: {role}" in head and "tools: Read, Write, Edit, Bash\n" in head
        assert f"{role}.md" in readme
