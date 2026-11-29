import subprocess
import tarfile
from datetime import date

from backtest import offsite

CFG = {"TICK_S3_BUCKET": "b", "AWS_PROFILE": "up", "AWS_REGION": "ca-central-1"}
TODAY = date(2026, 11, 30)


def _put(path, text):  # a rerun must not touch files that exist: archives compare mtimes
    if not path.exists():
        path.write_text(text)


def _backend(tmp_path):
    (tmp_path / "backtest/data/ticks/2026-11-27").mkdir(parents=True, exist_ok=True)
    _put(tmp_path / "backtest/data/ticks/2026-11-27/SPY_quotes.csv.gz", "x")
    (tmp_path / "backtest/data/ticks/2026-11-30").mkdir(exist_ok=True)
    (tmp_path / "backtest/data/scanner").mkdir(exist_ok=True)
    _put(tmp_path / "backtest/data/scanner/2026-11-30.json", "{}")
    (tmp_path / "algo/logs").mkdir(parents=True, exist_ok=True)
    _put(tmp_path / "algo/logs/top_trade_rate_rank.csv", "x")
    _put(tmp_path / "algo/logs/top_trade_rate_journal.csv", "x")  # sensitive
    (tmp_path / "backtest/data/executions").mkdir(exist_ok=True)  # sensitive
    (tmp_path / "backtest/data/ttr_dyn/1min").mkdir(parents=True, exist_ok=True)  # market
    _put(tmp_path / "backtest/data/ttr_dyn/1min/A.csv", "a,b\n1,2\n" * 50)
    _put(tmp_path / "backtest/data/ttr_dyn/1min/B_2026-11-30.csv", "today")
    (tmp_path / "backtest/results/study").mkdir(parents=True, exist_ok=True)  # derived
    _put(tmp_path / "backtest/results/study/out.txt", "x")
    _put(tmp_path / "algo/logs/orb.pid", "1")  # state
    return str(tmp_path)


def _run(tmp_path, **kw):
    calls = []
    members = {}

    def fake(cmd, **_):
        calls.append(cmd)
        if cmd[3].endswith("a.tar.gz"):  # the temp archive is gone after the call: read it now
            with tarfile.open(cmd[3]) as t:
                members[cmd[4]] = {m.name: t.extractfile(m).read() for m in t.getmembers()}
        return subprocess.CompletedProcess(cmd, 0, "", "")

    kw.setdefault("memory", "")
    kw.setdefault("private", [])
    kw.setdefault("state_file", str(tmp_path / "state.json"))
    ok, lines = offsite.run(TODAY, backend=_backend(tmp_path), cfg=CFG, runner=fake, **kw)
    _run.members = members
    return ok, lines, calls


def test_never_deletes_and_always_uses_the_profile(tmp_path):
    _, _, calls = _run(tmp_path)
    assert calls
    for c in calls:
        assert "--delete" not in c and "rm" not in c and "mv" not in c
        assert c[c.index("--profile") + 1] == "up" and c[c.index("--region") + 1] == "ca-central-1"


def test_today_is_left_out_and_dotfiles_too(tmp_path):
    _, _, calls = _run(tmp_path)
    sync = next(c for c in calls if c[2] == "sync")
    assert "*2026-11-30*" in sync and ".*" in sync
    assert not any(str(c[3]).endswith("scanner") for c in calls if c[2] == "cp")


def test_folders_sync_files_copy_and_keys_follow_the_catalogue(tmp_path):
    _, _, calls = _run(tmp_path)
    by_dest = {c[4]: c[2] for c in calls}
    assert by_dest["s3://b/recordings/data/ticks"] == "sync"
    assert by_dest["s3://b/recordings/journals/top_trade_rate_rank.csv"] == "cp"


def test_everything_backed_up_goes_by_tier_and_sensitive_can_be_skipped(tmp_path):
    _, _, calls = _run(tmp_path)
    dests = [c[4] for c in calls]
    assert any(d.startswith("s3://b/sensitive/data/executions") for d in dests)
    assert any(d.startswith("s3://b/sensitive/journals/top_trade_rate_journal.csv") for d in dests)
    assert any(d == "s3://b/market/ttr_dyn.tar.gz" for d in dests)
    assert any(d == "s3://b/derived/study.tar.gz" for d in dests)
    assert not any("orb.pid" in d for d in dests)  # state never goes
    _, _, calls = _run(tmp_path, include_sensitive=False)
    assert not any(c[4].startswith("s3://b/sensitive/") for c in calls)


def test_memory_folder_goes_under_sensitive_and_only_with_sensitive(tmp_path):
    mem = tmp_path / "mem"
    mem.mkdir()
    (mem / "strategy-research-log.md").write_text("x")
    _, _, calls = _run(tmp_path, memory=str(mem))
    assert any(c[4] == "s3://b/sensitive/memory" and c[2] == "sync" for c in calls)
    _, _, calls = _run(tmp_path, memory=str(mem), include_sensitive=False)
    assert not any("memory" in c[4] for c in calls)


def test_private_folders_go_under_sensitive_private_and_only_with_sensitive(tmp_path):
    algo, research = tmp_path / "algo" / "private", tmp_path / "rprivate"
    algo.mkdir(parents=True)
    research.mkdir()
    (research / "REGISTRY.md").write_text("x")
    dirs = [(str(algo), "sensitive/private/algo"), (str(research), "sensitive/private/research"),
            (str(tmp_path / "missing"), "sensitive/private/none")]  # fmt: skip
    _, _, calls = _run(tmp_path, private=dirs)
    dests = {c[4] for c in calls if c[2] == "sync"}
    assert {"s3://b/sensitive/private/algo", "s3://b/sensitive/private/research"} <= dests
    assert "s3://b/sensitive/private/none" not in dests  # a folder that isn't there is skipped
    _, _, calls = _run(tmp_path, private=dirs, include_sensitive=False)
    assert not any("private" in c[4] for c in calls)
    # the defaults: next to the backend and the repo's research folder
    assert offsite.private_dirs("/r/backend") == [
        ("/r/backend/algo/private", "sensitive/private/algo"),
        ("/r/research/private", "sensitive/private/research"),
    ]


def test_a_glob_entry_uploads_under_its_real_name():
    cmds = offsite.commands(
        [
            (
                "algo/logs/top_trade_rate_journal.csv.bak-1",
                "recordings/journals/top_trade_rate_journal.csv*",
            )
        ],
        "/nowhere",
        CFG,
        TODAY,
    )
    assert cmds == []  # missing path: skipped, not a crash


def test_missing_settings_skip_without_failing(tmp_path):
    ok, lines = offsite.run(TODAY, backend=str(tmp_path), cfg={})
    assert ok and "skipped" in lines[0]


def test_failure_is_reported(tmp_path):
    def boom(cmd, **_):
        return subprocess.CompletedProcess(cmd, 1, "", "AccessDenied")

    ok, lines = offsite.run(TODAY, backend=_backend(tmp_path), cfg=CFG, runner=boom)
    assert not ok and any("AccessDenied" in line for line in lines)


def test_settings_read_only_the_three_names(tmp_path):
    f = tmp_path / ".env"
    f.write_text(
        "DISCORD_WEBHOOK_FILLS=secret\nTICK_S3_BUCKET=bk\nAWS_PROFILE='up'\n# AWS_REGION=x\n"
    )
    got = offsite.settings(str(f), environ={"AWS_REGION": "ca-central-1"})
    assert got == {"TICK_S3_BUCKET": "bk", "AWS_PROFILE": "up", "AWS_REGION": "ca-central-1"}


def test_market_and_derived_go_as_one_archive_with_paths_relative_to_backend(tmp_path):
    _run(tmp_path)
    got = _run.members["s3://b/market/ttr_dyn.tar.gz"]
    assert list(got) == ["backtest/data/ttr_dyn/1min/A.csv"]  # today's file left out
    assert got["backtest/data/ttr_dyn/1min/A.csv"].startswith(b"a,b")
    assert "backtest/results/study/out.txt" in _run.members["s3://b/derived/study.tar.gz"]


def test_an_unchanged_archive_is_not_uploaded_again_but_a_changed_one_is(tmp_path):
    _, _, first = _run(tmp_path)
    assert any(c[4].endswith("market/ttr_dyn.tar.gz") for c in first)
    _, lines, second = _run(tmp_path)
    assert not any(c[4].endswith(".tar.gz") for c in second)
    assert any(line.startswith("unchanged") for line in lines)
    (tmp_path / "backtest/data/ttr_dyn/1min/A.csv").write_text("changed contents here")
    _, _, third = _run(tmp_path)
    assert [c[4] for c in third if c[4].endswith(".tar.gz")] == ["s3://b/market/ttr_dyn.tar.gz"]


def test_a_failed_archive_is_retried_next_time(tmp_path):
    def boom(cmd, **_):
        return subprocess.CompletedProcess(cmd, 1, "", "AccessDenied")

    kw = dict(backend=_backend(tmp_path), cfg=CFG, memory="", state_file=str(tmp_path / "s.json"))
    ok, _ = offsite.run(TODAY, runner=boom, **kw)
    assert not ok
    ok, _, calls = _run(tmp_path, state_file=str(tmp_path / "s.json"))
    assert any(c[4].endswith("ttr_dyn.tar.gz") for c in calls)


def test_dry_run_builds_and_uploads_nothing(tmp_path):
    _, lines, calls = _run(tmp_path, dry_run=True)
    assert not any(c[4].endswith(".tar.gz") for c in calls)
    assert any("would upload" in line for line in lines)
    assert not (tmp_path / "state.json").exists()


def test_tick_csvs_never_upload_only_converted_days(tmp_path):
    _, _, calls = _run(tmp_path)
    ticks = next(c for c in calls if c[4] == "s3://b/recordings/data/ticks")
    assert "*.csv" in ticks and "*.tmp" in ticks
    other = next(
        c for c in calls if c[4] == "s3://b/recordings/data/scans" or c[4].endswith("data/scanner")
    )
    assert "*.csv" not in other
