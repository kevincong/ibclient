"""The read-only /algos dashboard API: running detection from the run
logger's pid marker, and latest-run summaries/tails classified by event."""

import os

import pytest

from app.services.algos import algo_service as algo_module
from app.services.algos.algo_service import AlgoService, classify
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
    assert classify("flatten requested: stopping and closing this algo's positions") == "info"
    assert classify("flatten finished; stopping") == "info"
    assert classify("algo running via http://x | stop=1.5x30mVol") == "info"
    # order flow's entry line mentions its stop; the pairs residual book logs filled / requested shares (#259)
    assert classify("[SOXX] scalp open 36 @ 137.62 (target +0.06% stop -0.05%)") == "fill"
    assert classify("[BMY] residual open short vs XLV (s=+1.68, beta 1.11): SELL 32/32") == "fill"
    assert classify("[XLE] residual hedge 0 -> 28: BUY 28/28") == "fill"
    assert classify("[AMGN] residual open short vs XLV (s=+1.70, beta 1.52): SELL 0/4") == "order"
    # the notifier's record of a posted message quotes "error" but is not one (12-01 alert loop)
    assert classify("posted to alerts: 🟠 top_trade_rate: 2 new error line(s) in its log") == "info"
    assert classify("posted to fills: `15:11:03` top_trade_rate entry BUY 21 WMB @ 70.90") == "info"
    assert classify("end-of-day flatten: closing 2 position(s)") == "exit"
    # The backend restarting for a deploy (11-27 12:15): not an algo error.
    assert (
        classify("GET /positions/ failed: ConnectError: All connection attempts failed") == "info"
    )
    assert classify("positions read failed; using the last good snapshot") == "info"
    assert classify("POST /orders/limit failed: HTTP 400 order rejected") == "error"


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
    from utils import run_logger

    monkeypatch.setattr(run_logger, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(run_logger.atexit, "register", lambda fn: None)
    run_logger._write_pid("orb")
    assert (tmp_path / "orb.pid").read_text() == str(os.getpid())
    assert AlgoService(log_dir=str(tmp_path))._running_pid("orb") == os.getpid()


# --- start / stop / flatten (real processes and signals) ---

FAKE_ALGO = """
import asyncio, sys
sys.path.insert(0, {algo_dir!r})
from utils.runtime import run_algo

MARK = {mark!r}

def note(text):
    with open(MARK, "a") as f:
        f.write(text + "\\n")

class FakeAlgo:
    async def run(self):
        note("running")
        while True:
            await asyncio.sleep(0.05)

    async def flatten_owned(self):
        note("flattened")

    async def close(self):
        note("closed")

run_algo(FakeAlgo(), lambda msg: print(msg, flush=True))
"""


def _wait_for(predicate, timeout=10.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def controls(tmp_path, monkeypatch):
    """The real AlgoService launching a fake 'orb' script that goes through
    utils.runtime.run_algo, so signals are handled exactly like a real algo."""
    algo_dir = tmp_path / "algo"
    algo_dir.mkdir()
    mark = tmp_path / "marks.txt"
    real_algo_dir = os.path.dirname(algo_module.ALGO_DIR + "/")
    (algo_dir / "opening_range_breakout_algo.py").write_text(
        FAKE_ALGO.format(algo_dir=real_algo_dir, mark=str(mark))
    )
    service = AlgoService(log_dir=str(tmp_path / "logs"))
    monkeypatch.setattr(algo_module, "ALGO_DIR", str(algo_dir))
    monkeypatch.setattr(algo_module, "algo_service", service)
    monkeypatch.setattr("app.api.algos.algo_service", service)
    marks = lambda: mark.read_text().split() if mark.exists() else []  # noqa: E731
    yield service, marks, algo_dir
    for proc in service._procs.values():  # never leak a child process
        proc.kill()


def test_start_stop_and_flatten_an_algo(controls):
    service, marks, _ = controls

    started = api_request("POST", "/algos/orb/start").json()
    assert started["success"] and started["data"]["status"] == "started"
    assert _wait_for(lambda: "running" in marks())
    orb = {a["key"]: a for a in api_request("GET", "/algos/").json()["data"]}["orb"]
    assert orb["running"] and orb["pid"] == started["data"]["pid"]

    again = api_request("POST", "/algos/orb/start")
    assert again.status_code == 400 and "already running" in again.json()["detail"]

    # Stop and flatten: the algo closes its own positions, then exits.
    flat = api_request("POST", "/algos/orb/stop", params={"flatten": "true"}).json()
    assert flat["data"]["status"] == "flattening"
    assert _wait_for(lambda: service._running_pid("orb") is None)
    assert marks() == ["running", "flattened", "closed"]

    # Plain stop: exits cleanly without touching positions.
    api_request("POST", "/algos/orb/start")
    assert _wait_for(lambda: marks().count("running") == 2)
    stopped = api_request("POST", "/algos/orb/stop").json()
    assert stopped["data"]["status"] == "stopped"
    assert marks()[3:] == ["running", "closed"], "plain stop must not flatten"

    not_running = api_request("POST", "/algos/orb/stop")
    assert not_running.status_code == 400 and "not running" in not_running.json()["detail"]
    assert api_request("POST", "/algos/nope/start").status_code == 404


def test_start_reports_an_immediate_crash(controls):
    _, _, algo_dir = controls
    (algo_dir / "opening_range_breakout_algo.py").write_text("raise SystemExit('bad config')\n")
    response = api_request("POST", "/algos/orb/start")
    assert response.status_code == 400
    assert "exited immediately" in response.json()["detail"]
    assert "bad config" in response.json()["detail"]


REAL_ALGO_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "..", "algo")
)


def test_start_with_sessions_passes_them_to_the_algo(controls, monkeypatch):
    """Algos with configurable sessions get the chosen ones via their env
    variable; fixed-session algos and unknown sessions are refused."""
    _, marks, algo_dir = controls
    ttr_entry = next(a for a in algo_module.ALGOS if a["key"] == "top_trade_rate")
    monkeypatch.setitem(ttr_entry, "configurable_sessions", ["RTH", "EXT", "OVERNIGHT"])
    script = FAKE_ALGO.replace(
        'note("running")', 'note("sessions:" + __import__("os").environ.get("TTR_SESSIONS", "-"))'
    )
    (algo_dir / "top_trade_rate_algo.py").write_text(
        script.format(algo_dir=REAL_ALGO_DIR, mark=str(algo_dir.parent / "marks.txt"))
    )
    started = api_request(
        "POST", "/algos/top_trade_rate/start", json={"sessions": ["ext", "RTH"]}
    ).json()
    assert started["success"], started
    assert started["data"]["sessions"] == ["RTH", "EXT"]
    assert _wait_for(lambda: "sessions:RTH,EXT" in marks())
    api_request("POST", "/algos/top_trade_rate/stop")

    fixed = api_request("POST", "/algos/orb/start", json={"sessions": ["EXT"]})
    assert fixed.status_code == 400 and "fixed sessions" in fixed.json()["detail"]
    bad = api_request("POST", "/algos/top_trade_rate/start", json={"sessions": ["WEEKEND"]})
    assert bad.status_code == 400 and "subset" in bad.json()["detail"]


def test_start_sets_the_algos_pinned_run_env(controls, monkeypatch):
    """ORB's forward-test universe is pinned in the registry: a dashboard start
    runs those symbols even when the backend's env says otherwise."""
    from app.services.algos import algo_service as svc

    _, marks, algo_dir = controls
    monkeypatch.setenv("ORB_SYMBOLS", "AAA")
    script = FAKE_ALGO.replace(
        'note("running")', 'note("symbols:" + __import__("os").environ.get("ORB_SYMBOLS", "-"))'
    )
    (algo_dir / "opening_range_breakout_algo.py").write_text(
        script.format(algo_dir=REAL_ALGO_DIR, mark=str(algo_dir.parent / "marks.txt"))
    )
    started = api_request("POST", "/algos/orb/start").json()
    assert started["success"], started
    assert started["data"]["run_env"] == {"ORB_SYMBOLS": svc.ORB_FORWARD_TEST_SYMBOLS}
    assert _wait_for(lambda: f"symbols:{svc.ORB_FORWARD_TEST_SYMBOLS}" in marks())
    api_request("POST", "/algos/orb/stop")
    assert len(svc.ORB_FORWARD_TEST_SYMBOLS.split(",")) == 9
    listed = {a["key"]: a for a in api_request("GET", "/algos/").json()["data"]}
    assert listed["orb"]["run_env"]["ORB_SYMBOLS"] == svc.ORB_FORWARD_TEST_SYMBOLS
    assert "run_env" not in listed["option_regime"]
    assert listed["soxl_soxs"]["run_env"] == {"SOXL_DISASTER_STOP_PCT": "0.10"}


def test_soxl_run_env_turns_its_disaster_stop_on():
    """The dashboard's Start passes run_env as environment variables; the
    algo reads the stop at import, so check it in a fresh interpreter."""
    import subprocess
    import sys

    soxl = next(a for a in algo_module.ALGOS if a["key"] == "soxl_soxs")
    env = {**os.environ, **soxl["run_env"]}
    code = (
        "import soxl_soxs_momentum_algo as sx;"
        "print(sx.DISASTER_STOP_PCT, sx.DISASTER_LIMIT_PCT, sx.RULE, sx.STOP_LOSS_PCT)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=REAL_ALGO_DIR, env=env, capture_output=True, text=True
    )
    assert out.stdout.split() == ["0.1", "0.02", "after_fall", "0.08"], out.stderr


def test_active_sessions_come_from_the_run_banner(logs):
    (logs / "top_trade_rate_20260703_090000.log").write_text(
        "[09:00:00] algo running via http://x | sessions=RTH,EXT max_open=4\n"
    )
    algos = {a["key"]: a for a in api_request("GET", "/algos/").json()["data"]}
    assert algos["top_trade_rate"]["active_sessions"] == ["RTH", "EXT"]
    assert algos["top_trade_rate"]["configurable_sessions"] == ["RTH"]
    assert algos["orb"]["active_sessions"] == ["RTH"]  # fixed default


def test_algo_folder_holds_only_real_algos():
    """backend/algo/ is for trading algos; shared code and tools go in utils/."""
    py_files = {f for f in os.listdir(REAL_ALGO_DIR) if f.endswith(".py")}
    assert py_files and all(f.endswith("_algo.py") for f in py_files), sorted(py_files)
    for algo in algo_module.ALGOS:
        script = os.path.join(algo_module.ALGO_DIR, algo["script"])
        assert os.path.isfile(script), algo["key"]
        is_trading = algo.get("trades", True)
        assert is_trading == algo["script"].endswith("_algo.py"), algo["key"]


def test_every_algo_carries_its_lifecycle_stage(logs):
    from app.services.algos.algo_service import STAGES

    algos = {a["key"]: a for a in api_request("GET", "/algos/").json()["data"]}
    for key, algo in algos.items():
        assert algo["stage"] in STAGES, key
        assert algo["verdict"].strip(), key
    # Non-trading tools are "tool"; no trading algo is.
    assert all((a["stage"] == "tool") == (a.get("trades") is False) for a in algos.values())
    assert algos["orb"]["stage"] == "paper"


def _ledger(
    folder, key: str, shares: dict[str, float], updated: dict[str, float] | None = None
) -> None:
    import json

    entries = {s: {"shares": n, "updated": (updated or {}).get(s, 0.0)} for s, n in shares.items()}
    (folder / f"{key}.owned.json").write_text(json.dumps(entries))


def test_a_stopped_algos_ledger_is_cut_to_what_the_account_holds(tmp_path):
    """Seen 2026-11-24: an empty account, yet the dashboard marked NVDA, SOXL
    and SOXS as gap continuation's, from a ledger that only shrinks when its
    algo runs."""
    _ledger(tmp_path, "gap_continuation", {"NVDA": 9, "SOXL": 29, "SOXS": -26, "FCX": -29})
    service = AlgoService(log_dir=str(tmp_path))
    held = {"SOXL": 10, "SOXS": 40, "FCX": -50}  # SOXS held the other way; NVDA gone
    gap = next(a for a in service.list_algos(held=held) if a["key"] == "gap_continuation")
    assert gap["owned"] == {"SOXL": 10, "FCX": -29}  # cut to the holding, never grown
    assert sorted(gap["owned_stale"]) == ["NVDA", "SOXS"]
    assert "NVDA" in (tmp_path / "gap_continuation.owned.json").read_text()  # file untouched


def test_a_running_algos_ledger_and_unknown_positions_are_left_alone(tmp_path):
    import time

    _ledger(tmp_path, "orb", {"AAPL": 5}, {"AAPL": time.time() - 5})
    (tmp_path / "orb.pid").write_text(str(os.getpid()))  # running
    _ledger(tmp_path, "top_trade_rate", {"MU": 6})
    service = AlgoService(log_dir=str(tmp_path))
    rows = {a["key"]: a for a in service.list_algos(held={})}
    assert rows["orb"]["owned"] == {"AAPL": 5}  # a fresh fill may not show in positions yet
    assert rows["top_trade_rate"]["owned"] == {} and rows["top_trade_rate"]["owned_stale"] == ["MU"]
    service.held_stock = lambda: None  # IB not connected: nobody can tell
    unknown = {a["key"]: a for a in service.list_algos()}
    assert unknown["top_trade_rate"]["owned"] == {"MU": 6}


def test_a_running_algo_with_an_outdated_run_env_is_flagged(controls, monkeypatch):
    """An algo reads its env once: after a registry change (e.g. a new
    PAPER_SYMBOLS split) the running process keeps the old values until it is
    restarted, and /algos/ says so (11-27: ttr kept excluding XLF, not SOXX)."""
    from app.services.algos import algo_service as svc

    service, marks, _ = controls
    started = api_request("POST", "/algos/orb/start").json()
    assert started["success"], started
    assert _wait_for(lambda: "running" in marks())
    listed = lambda: {a["key"]: a for a in api_request("GET", "/algos/").json()["data"]}  # noqa: E731
    assert listed()["orb"]["run_env_stale"] == {}
    assert listed()["vwap_reversion"]["run_env_stale"] is None  # not running: unknown

    monkeypatch.setitem(svc._BY_KEY["orb"]["run_env"], "ORB_SYMBOLS", "AAA,BBB")
    stale = listed()["orb"]["run_env_stale"]
    assert stale == {"ORB_SYMBOLS": {"running": svc.ORB_FORWARD_TEST_SYMBOLS, "current": "AAA,BBB"}}

    # A restart picks the new values up.
    api_request("POST", "/algos/orb/stop")
    assert _wait_for(lambda: service._running_pid("orb") is None)
    assert listed()["orb"]["run_env_stale"] is None
    api_request("POST", "/algos/orb/start")
    assert _wait_for(lambda: marks().count("running") == 2)
    assert listed()["orb"]["run_env_stale"] == {}
    api_request("POST", "/algos/orb/stop")


def test_run_env_stale_is_unknown_for_a_process_this_backend_did_not_start(tmp_path):
    service = AlgoService(log_dir=str(tmp_path))
    (tmp_path / "orb.run_env.json").write_text('{"pid": 1, "run_env": {"ORB_SYMBOLS": "OLD"}}')
    assert service.run_env_stale("orb", 2) is None  # another process wrote the record
    assert service.run_env_stale("orb", 1) == {
        "ORB_SYMBOLS": {"running": "OLD", "current": algo_module.ORB_FORWARD_TEST_SYMBOLS}
    }
    (tmp_path / "orb.run_env.json").write_text("not json")
    assert service.run_env_stale("orb", 1) is None


def _order(oid, symbol, action, kind, qty, ref, status="PreSubmitted"):
    return {
        "orderId": oid,
        "symbol": symbol,
        "action": action,
        "orderType": kind,
        "quantity": qty,
        "status": status,
        "orderRef": ref,
    }


def test_protection_flags_doubled_and_missing_stops(tmp_path):
    """Paper 2026-11-27: ORB's restart left AVGO / TSLA / QCOM with two live
    SELL stops each (found by hand). /algos/ now says so per owned symbol."""
    _ledger(tmp_path, "orb", {"AVGO": 3, "TSLA": 1, "QCOM": 4, "META": 2})
    _ledger(tmp_path, "top_trade_rate", {"SOXX": 3, "SNDK": -6, "HPE": -33})
    _ledger(tmp_path, "etf_dual_momentum", {"SCHX": 72})
    held = {
        "AVGO": 3,
        "TSLA": 1,
        "QCOM": 4,
        "META": 2,
        "SOXX": 41,
        "SNDK": -6,
        "HPE": -33,
        "SCHX": 72,
    }
    orders = [
        _order(1, "AVGO", "SELL", "STP", 3, "algo:orb"),
        _order(2, "AVGO", "SELL", "STP", 3, "algo:orb"),  # the doubled stop
        _order(3, "TSLA", "SELL", "TRAIL", 1, "algo:orb"),
        _order(4, "QCOM", "SELL", "STP", 4, "algo:orb", status="Cancelled"),  # gone
        _order(5, "QCOM", "SELL", "LMT", 4, "algo:orb"),  # a take-profit protects nothing
        _order(6, "META", "SELL", "STP", 1, "algo:orb"),
        _order(7, "SOXX", "SELL", "STP", 3, "algo:top_trade_rate"),
        _order(8, "SOXX", "SELL", "STP", 38, "algo:order_flow_imbalance"),  # another algo's
        _order(9, "SNDK", "BUY", "STP LMT", 6, "algo:top_trade_rate"),
        # an adjustable stop IB has turned into a trail (paper 2026-11-30: SNDK read "NO stop")
        _order(10, "HPE", "BUY", "FIX PEGGED", 33, "algo:top_trade_rate"),
    ]
    service = AlgoService(log_dir=str(tmp_path))
    by = {a["key"]: a for a in service.list_algos(held=held, orders=orders)}
    p = by["orb"]["protection"]
    assert {s: v["status"] for s, v in p.items()} == {
        "AVGO": "over",
        "TSLA": "ok",
        "QCOM": "none",
        "META": "under",
    }
    assert p["AVGO"]["covered"] == 6 and [o["orderId"] for o in p["AVGO"]["orders"]] == [1, 2]
    assert p["QCOM"]["expected"] is True
    t = by["top_trade_rate"]["protection"]
    assert t["SOXX"]["status"] == "ok" and t["SOXX"]["covered"] == 3  # ofi's stop isn't ttr's
    assert t["SNDK"]["status"] == "ok"  # a short is covered by BUY stops
    assert t["HPE"]["status"] == "ok"  # a converted adjustable stop still protects
    dm = by["etf_dual_momentum"]["protection"]["SCHX"]
    assert (dm["status"], dm["expected"]) == ("none", False)  # no stop by design
    assert by["book_recorder"]["protection"] is None  # records only
    assert all(a["protection"] is None for a in service.list_algos(held=held))  # no IB: unknown


def test_a_running_algos_settled_ledger_is_cut_to_the_account(tmp_path):
    """Paper 2026-11-27: ORB flattened AVGO / TSLA at 12:55 and then sat idle,
    so its ledger (shrunk only on its own positions reads) kept them and
    /algos/ showed them owned at 13:06, which blocked a guarded restart. A
    running algo's entries older than the fresh-fill window are cut like a
    stopped one's; a fresh one stays; the file is left to the algo."""
    import time

    old, fresh = time.time() - 600, time.time() - 5
    _ledger(
        tmp_path,
        "orb",
        {"AVGO": 3, "TSLA": 1, "QCOM": 4, "META": 2},
        {"AVGO": old, "TSLA": old, "QCOM": old, "META": fresh},
    )
    (tmp_path / "orb.pid").write_text(str(os.getpid()))  # running
    service = AlgoService(log_dir=str(tmp_path))
    algos = service.list_algos(held={"QCOM": 2, "SPY": 10}, orders=[])
    orb = next(a for a in algos if a["key"] == "orb")
    assert orb["running"]
    assert orb["owned"] == {"QCOM": 2, "META": 2}  # QCOM cut to the holding, META a fresh fill
    assert sorted(orb["owned_stale"]) == ["AVGO", "TSLA"]
    # #149's stop check sees the cut ledger: no "unprotected" alarm for the
    # flat AVGO / TSLA (shown on paper 11-27 14:20 before this change).
    assert set(orb["protection"]) == {"QCOM", "META"}
    # META: a fresh fill the account doesn't show, no stop: pending, not "none" (12-03 ARM)
    assert orb["protection"]["META"]["status"] == "pending"
    assert orb["protection"]["QCOM"]["status"] == "none"  # settled and held: a real gap
    assert "AVGO" in (tmp_path / "orb.owned.json").read_text()
