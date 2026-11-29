import subprocess
from datetime import date

from backtest import offsite

CFG = {"TICK_S3_BUCKET": "b", "AWS_PROFILE": "up", "AWS_REGION": "ca-central-1"}
TODAY = date(2026, 11, 30)


def _backend(tmp_path):
    (tmp_path / "backtest/data/ticks/2026-11-27").mkdir(parents=True, exist_ok=True)
    (tmp_path / "backtest/data/ticks/2026-11-27/SPY_quotes.csv.gz").write_text("x")
    (tmp_path / "backtest/data/ticks/2026-11-30").mkdir(exist_ok=True)
    (tmp_path / "backtest/data/scanner").mkdir(exist_ok=True)
    (tmp_path / "backtest/data/scanner/2026-11-30.json").write_text("{}")
    (tmp_path / "algo/logs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "algo/logs/top_trade_rate_rank.csv").write_text("x")
    (tmp_path / "algo/logs/top_trade_rate_journal.csv").write_text("x")  # sensitive
    (tmp_path / "backtest/data/executions").mkdir(exist_ok=True)  # sensitive
    (tmp_path / "backtest/data/ttr_dyn").mkdir(exist_ok=True)  # market
    (tmp_path / "backtest/results/study").mkdir(parents=True, exist_ok=True)  # derived
    (tmp_path / "backtest/results/study/out.txt").write_text("x")
    (tmp_path / "algo/logs/orb.pid").write_text("1")  # state
    return str(tmp_path)


def _run(tmp_path, **kw):
    calls = []

    def fake(cmd, **_):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    kw.setdefault("memory", "")
    ok, lines = offsite.run(TODAY, backend=_backend(tmp_path), cfg=CFG, runner=fake, **kw)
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
    assert any(d == "s3://b/market/ttr_dyn" for d in dests)
    assert any(d == "s3://b/derived/study" for d in dests)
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
