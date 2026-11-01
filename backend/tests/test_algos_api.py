"""The read-only /algos dashboard API: running detection from the run
logger's pid marker, and latest-run summaries/tails classified by event."""

import os

import pytest

from app.services import algo_service as algo_module
from app.services.algo_service import AlgoService, classify
from conftest import api_request

RUN_LOG = """\
[13:14:29] algo running via http://localhost:8000
[13:14:30] [ABC] BUY 10 marketable-limit @ 6.87 (ref 6.92)
[13:14:31] [ABC] filled 10 @ 6.86 | vol-scaled stop @ 6.70 (2.33%)
[13:20:00] [ABC] +0.9% -> banked 5 @ 6.95 (+0.45) | dailyPnL=+0.45
[13:30:00] [ABC] exited ~@ 7.10 realized=+1.20 | dailyPnL=+1.65 | cooldown 10m
[13:31:00] [XYZ] skip: score 0.31 < MIN_SCORE 0.45
[13:32:00] scan loop error: boom
"""


@pytest.fixture
def logs(tmp_path, monkeypatch):
    service = AlgoService(log_dir=str(tmp_path))
    monkeypatch.setattr(algo_module, "algo_service", service)
    monkeypatch.setattr("app.api.algos.algo_service", service)
    (tmp_path / "top_trade_rate_20260701_090000.log").write_text("[09:00:00] old run\n")
    (tmp_path / "top_trade_rate_20260702_131351.log").write_text(RUN_LOG)
    return tmp_path


def test_classify_event_kinds():
    assert classify("[ABC] filled 10 @ 6.86 | hard stop @ 6.70") == "fill"
    assert classify("[ABC] exited ~@ 7.10 realized=+1.20") == "exit"
    assert classify("[ABC] BUY 10 marketable-limit @ 6.87") == "order"
    assert classify("[ABC] +1.0R -> stop ratcheted to breakeven @ 6.86") == "risk"
    assert classify("[XYZ] skip: no price") == "skip"
    assert classify("monitor loop error: timeout") == "error"
    assert classify("stopping (keyboard interrupt)") == "info"


def test_list_reports_latest_run_and_running_state(logs):
    body = api_request("GET", "/algos/").json()
    assert body["success"] is True
    algos = {a["key"]: a for a in body["data"]}
    ttr = algos["top_trade_rate"]
    assert ttr["running"] is False and ttr["pid"] is None
    run = ttr["last_run"]
    assert run["file"] == "top_trade_rate_20260702_131351.log"  # newest run wins
    assert run["started_at"] == "2026-07-02T13:13:51"
    assert run["counts"]["fill"] == 1 and run["counts"]["exit"] == 2
    assert run["counts"]["error"] == 1 and run["counts"]["skip"] == 1
    assert run["realized"] == 1.2
    assert run["symbols"] == ["ABC"]
    assert run["last_line"]["kind"] == "error"
    assert algos["orb"]["last_run"] is None

    # A pid marker for a live process marks the algo running; a dead one doesn't.
    (logs / "top_trade_rate.pid").write_text(str(os.getpid()))
    ttr = {a["key"]: a for a in api_request("GET", "/algos/").json()["data"]}["top_trade_rate"]
    assert ttr["running"] is True and ttr["pid"] == os.getpid()
    (logs / "top_trade_rate.pid").write_text("999999999")
    ttr = {a["key"]: a for a in api_request("GET", "/algos/").json()["data"]}["top_trade_rate"]
    assert ttr["running"] is False


def test_log_tail_is_parsed_and_bounded(logs):
    body = api_request("GET", "/algos/top_trade_rate/log", params={"lines": 3}).json()
    lines = body["data"]["lines"]
    assert [ln["time"] for ln in lines] == ["13:30:00", "13:31:00", "13:32:00"]
    assert lines[0] == {
        "time": "13:30:00",
        "text": "[ABC] exited ~@ 7.10 realized=+1.20 | dailyPnL=+1.65 | cooldown 10m",
        "kind": "exit",
        "symbol": "ABC",
    }
    assert api_request("GET", "/algos/orb/log").json()["data"]["lines"] == []
    assert api_request("GET", "/algos/../etc/log").status_code == 404
    assert api_request("GET", "/algos/nope/log").status_code == 404


def test_health_reports_market_session():
    body = api_request("GET", "/health").json()
    assert body["session"] in {"RTH", "EXT", "OVERNIGHT", "CLOSED"}
    assert body["ny_time"]


def test_run_logger_writes_pid_marker(tmp_path, monkeypatch):
    import run_logger

    monkeypatch.setattr(run_logger, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(run_logger.atexit, "register", lambda fn: None)
    run_logger._write_pid("orb")
    assert (tmp_path / "orb.pid").read_text() == str(os.getpid())
    assert AlgoService(log_dir=str(tmp_path))._running_pid("orb") == os.getpid()
