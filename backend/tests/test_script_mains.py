"""The scripts as they are run: ``main()`` with its arguments, against a small web server standing in for the
backend. Their parts have tests of their own; here it is the exit code a routine relies on, what a run without
``--orders`` / ``--yes`` sends (nothing that trades), and what happens when something doesn't answer."""

import importlib.util
import json
import os
import sys
import threading
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import main as app_main
from app.core.market_calendar import NY

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
HEALTH = {
    "mode": "paper_trading", "accounts": ["DU1234567"], "ib_connected": True, "ib_server_connected": True,
    "market_data": {"live": True, "blocked": []}, "session": "RTH", "server_version": 230,
    "portfolio": {"synced": True}, "ib_runtime": {},
}  # fmt: skip


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Server:
    """Answers with ``answers[path without its query]``: (status, body), or 200 and that body. ``asked``
    lists (method, path, body)."""

    def __init__(self):
        self.answers: dict = {"/health": HEALTH}
        self.other = lambda method, path: (404, {"success": False, "detail": "no such thing"})
        self.asked: list = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else None
                outer.asked.append((self.command, self.path, body))
                path = self.path.split("?")[0]
                got = outer.answers.get(path)
                got = outer.other(self.command, path) if got is None else got
                status, doc = got if isinstance(got, tuple) else (200, got)
                raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = answer

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def server():
    server = Server()
    yield server
    server.close()


@pytest.fixture
def nobody():
    """The address of a backend that isn't there."""
    server = Server()
    server.close()
    return server.url


@pytest.fixture
def run(monkeypatch, capsys):
    def call(script, *args):
        monkeypatch.setattr(sys, "argv", [script.__name__, *map(str, args)])
        code = script.main()
        return code, capsys.readouterr().out

    return call


def data(x):
    return {"success": True, "data": x}


# ---- smoke.py


def everything(method, path):
    """An answer of the right shape for every route the read sweep asks."""
    shapes = {
        "/orders/executions": [{"orderId": 5, "symbol": "KO"}],
        "/options/chain/SPY": {"expirations": ["20270115", "20270219"], "strikes": [680.0, 690.0]},
        "/news/headlines/AAPL": [{"providerCode": "BZ", "articleId": "BZ$1/x"}],
        "/watchlist/": {"watchlists": ["rsi"]},
        "/market/depth/active": [{"symbol": "SPY"}],
        "/backtests/": {"runs": [{"id": "orb_run_1"}]},
        "/positions/": [{"symbol": "SCHX", "position": 5}],
        "/algos/": [{"key": "orb", "owned": {}, "run_env": {}}],
        "/market/quote/KO": {"bid": 40.0, "ask": 40.02, "live": True},
    }
    if path in ("/orders/999999999", "/market/quote/NOTASYMBOLX", "/algos/nope/log"):
        return 404, {"success": False, "detail": "not found"}
    return 200, data(shapes.get(path, {"ok": 1}))


def test_smoke_without_orders_trades_nothing_and_asks_every_route(server, run):
    smoke = load("smoke")
    server.answers["/openapi.json"] = {"paths": app_main.app.openapi()["paths"]}
    server.answers["/"] = {"status": "ok"}
    server.other = everything
    _, out = run(smoke, "--backend", server.url)
    sent = {path for method, path, _ in server.asked if method == "POST"}
    assert sent == {
        "/options/order/preview", "/options/strategy/preview", "/watchlist/reload",
        "/orders/cancel/999999999",  # an order that doesn't exist: the guards are tried on it
    }  # fmt: skip
    assert "route not checked" not in out
    assert " FAIL  route" not in out and "routes called" in out
    # this server has neither guard nor store of answers: a run against such a backend must not pass
    assert "FAIL" in out and "GUARD cross-site POST refused" in out


def test_smoke_says_when_the_backend_is_not_there(nobody, run):
    code, out = run(load("smoke"), "--backend", nobody)
    assert code == 1 and "not reachable" in out


@pytest.mark.parametrize("option", ["--orders", "--session-orders"])
def test_smoke_refuses_its_order_phase_on_a_live_account(server, run, option):
    smoke = load("smoke")
    server.answers |= {
        "/openapi.json": {"paths": {}},
        "/health": HEALTH | {"mode": "live_trading", "accounts": ["U1"]},
    }
    server.other = everything
    code, out = run(smoke, "--backend", server.url, option, "KO")
    assert code == 1 and "refused" in out
    assert not [
        p
        for m, p, _ in server.asked
        if m == "POST" and p in ("/orders/limit", "/orders/stop", "/positions/close/KO")
    ]


# ---- preflight.py


@pytest.fixture
def preflight(monkeypatch, tmp_path):
    script = load("preflight")
    monkeypatch.setattr(script, "ROOT", str(tmp_path))
    monkeypatch.setattr(
        script, "check_dashboard", lambda: [("WARN", "dashboard: asked")]
    )  # not the real one
    (tmp_path / "backend/backtest/data/executions").mkdir(parents=True)
    return script


def test_preflight_passes_on_a_healthy_backend_and_fails_on_a_live_one(server, run, preflight):
    server.answers["/algos/"] = data([])
    code, out = run(preflight, "--backend", server.url, "--skip-aws", "--min-free-gb", 0)
    assert "0 FAIL" in out and code == 0 and "[WARN] dashboard: asked" in out
    server.answers["/health"] = HEALTH | {"mode": "live_trading", "accounts": ["U7654321"]}
    code, out = run(preflight, "--backend", server.url, "--skip-aws", "--min-free-gb", 0)
    assert code == 1 and "do not act" in out and "7654321" not in out


def test_preflight_without_a_backend_is_a_fail_and_goes_on(nobody, run, preflight):
    code, out = run(preflight, "--backend", nobody, "--skip-aws", "--min-free-gb", 0)
    assert (
        code == 1 and "not answering" in out and "stop quotes" not in out.split("not answering")[0]
    )


def test_preflight_goes_on_when_the_dashboard_cant_be_checked(server, run, preflight, monkeypatch):
    def broken():
        raise AttributeError("'list' object has no attribute 'get'")

    monkeypatch.setattr(preflight, "check_dashboard", broken)
    server.answers["/algos/"] = data([])
    code, out = run(preflight, "--backend", server.url, "--skip-aws", "--min-free-gb", 0)
    assert "[WARN] dashboard not checked: AttributeError" in out and "GB free" in out
    assert code == 0 and "0 FAIL, " in out


def test_preflight_reads_the_saved_days(preflight, tmp_path):
    folder = tmp_path / "backend/backtest/data/executions"
    backend = str(tmp_path / "backend")
    assert preflight.last_saved_fills(backend) == [] and preflight.last_saved_days(backend) == []
    for day, rows in (
        ("2026-12-22", [{"a": 1}]),
        ("2026-12-23", [{"a": 2}]),
        ("2026-12-24", {"broken": 1}),
    ):
        (folder / f"{day}.json").write_text(json.dumps(rows))
    (folder / "excluded.json").write_text("[]")
    assert preflight.last_saved_days(backend, 2) == [("2026-12-23", [{"a": 2}]), ("2026-12-24", [])]
    (folder / "2026-12-24.json").unlink()
    assert preflight.last_saved_fills(backend) == [{"a": 2}]


def test_preflight_asks_aws_and_survives_without_it(preflight, monkeypatch):
    monkeypatch.setenv("PATH", "/nowhere")
    code, text = preflight.aws(["--version"])
    assert code == 1 and "aws" in text
    assert (
        "AWS_REGION missing"
        in preflight.check_aws({"TICK_S3_BUCKET": "b", "AWS_PROFILE": "p"})[0][1]
    )


# ---- pnl_check.py and algo_activity.py


def log(folder, name, text):
    """A run's log, last written at the close of 2026-12-23 (its lines carry no date)."""
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(text)
    closed = datetime(2026, 12, 23, 16, 0, tzinfo=NY).timestamp()
    os.utime(folder / name, (closed, closed))


def test_pnl_check_flags_the_algo_whose_log_disagrees(run, tmp_path):
    logs = tmp_path / "logs"
    log(logs, "orb_20261223_093000.log", "[10:05:00] [TSLA] exited (stop) realized=-20.00\n")
    log(
        logs,
        "gap_continuation_20261223_093000.log",
        "[15:55:00] [KO] exited (eod) realized=+12.00\n",
    )
    card = tmp_path / "scorecard.json"
    row = lambda algo, trades, net: {"algo": algo, "trades": trades, "net": net, "fees": 2.0}  # noqa: E731
    card.write_text(
        json.dumps(
            {"rows": [row("orb", 1, -21.0), row("gap_continuation", 1, -80.0), row("news", 0, 0.0)]}
        )
    )
    code, out = run(load("pnl_check"), "2026-12-23", card, logs)
    lines = {line.split()[1]: line for line in out.splitlines() if line.startswith("  ")}
    assert code == 0 and set(lines) == {"orb", "gap_continuation"}
    assert lines["orb"].split()[0] == "ok" and lines["gap_continuation"].split()[0] == "CHECK"
    assert "1 algo(s) to check" in out


def test_algo_activity_hides_what_an_error_line_quotes(run, tmp_path):
    log(
        tmp_path,
        "orb_20261223_093000.log",
        f"[09:30:00] started\n[10:05:00] cycle error: no such file {Path.home()}/x\n",
    )
    code, out = run(load("algo_activity"), "2026-12-23", tmp_path)
    assert code == 0 and "errors:" in out and str(Path.home()) not in out


# ---- the backup and the disk


@pytest.fixture
def backup(monkeypatch, tmp_path):
    from backtest import datasets, offsite

    script = load("verify_backup")
    settings = {
        "TICK_S3_BUCKET": "my-secret-bucket",
        "AWS_PROFILE": "up",
        "AWS_REGION": "ca-central-1",
    }
    monkeypatch.setattr(offsite, "settings", lambda: dict(settings))
    monkeypatch.setattr(offsite, "memory_dir", lambda: str(tmp_path / "memory"))
    (tmp_path / "memory").mkdir()
    monkeypatch.setattr(datasets, "backup_plan", lambda backend, sensitive: [])
    script.settings, script.plans = settings, []
    return script


def test_verify_backup_counts_what_is_missing_and_never_names_the_bucket(run, backup, monkeypatch):
    seen = []

    def verify(plan, backend, cfg, today, max_age_days):
        seen.append((plan, cfg["AWS_PROFILE"], max_age_days))
        return ["[MISS] recordings in my-secret-bucket"], 1

    monkeypatch.setattr(backup, "verify", verify)
    code, out = run(backup, "--profile", "restore", "--max-age-days", 5)
    assert code == 1 and "1 item(s) with something missing" in out and "my-secret-bucket" not in out
    assert seen[0][1:] == ("restore", 5) and seen[0][0][-1][1] == "sensitive/memory"
    monkeypatch.setattr(backup, "verify", lambda plan, *a, **k: (["[OK  ] all"], len(plan)))
    assert run(backup, "--no-sensitive")[0] == 0  # neither the memory folder nor anything else


def test_verify_backup_says_why_it_cannot_tell(run, backup, monkeypatch):
    def fails(*args, **kwargs):
        raise RuntimeError("AccessDenied for my-secret-bucket")

    monkeypatch.setattr(backup, "verify", fails)
    code, out = run(backup)
    assert code == 1 and "could not list the bucket: AccessDenied" in out and "my-secret" not in out
    del backup.settings["AWS_REGION"]
    code, out = run(backup)
    assert code == 1 and "AWS_REGION missing" in out


def test_verify_backup_names_a_few_of_many_missing_files_and_old_uploads(backup, monkeypatch):
    from backtest import offsite

    keys = {f"recordings/data/book/d{i}.csv": 10 for i in range(6)}
    monkeypatch.setattr(offsite, "expected_objects", lambda *a: (keys, []))
    old = (datetime.now(UTC) - timedelta(days=9)).isoformat()
    lines, problems = backup.verify(
        [], "", {}, date(2026, 12, 24), lambda cfg, top: {next(iter(keys)): (10, old)}
    )
    text = "\n".join(lines)
    assert (
        problems == 1
        and text.count("missing: ") == 3
        and "and 2 more" in text
        and "is 9 days old" in text
    )


def test_verify_backup_raises_ibs_last_word_when_aws_fails(backup):
    class Failed:
        returncode, stdout, stderr = 1, "", "noise\nAccessDenied: no\n"

    with pytest.raises(RuntimeError, match=r"^AccessDenied: no$"):
        backup.list_prefix(backup.settings, "recordings/", lambda *a, **k: Failed)


@pytest.mark.parametrize(("need", "code"), [(0, 0), (10**9, 1)])
def test_disk_report_warns_before_the_disk_is_full(run, monkeypatch, tmp_path, need, code):
    script = load("disk_report")
    monkeypatch.setattr(script, "ROOT", str(tmp_path))
    day = tmp_path / "backend/backtest/data/book/2026-12-23"
    day.mkdir(parents=True)
    (day / "KO.csv").write_text("x" * 100)
    (day.parent / "notes").mkdir()  # not a day
    got, out = run(script, "--min-free-gb", need)
    assert got == code and ("WARN" in out) is bool(code) and "recording" in out


# ---- agent_scores.py


def test_agent_scores_prints_what_is_known_with_and_without_a_backend(
    server, nobody, monkeypatch, capsys, tmp_path
):
    import asyncio

    from agents.journal import Journal

    script = load("agent_scores")
    journal = Journal(tmp_path)
    monkeypatch.setattr(script, "Journal", lambda: journal)
    for url in (server.url, nobody):
        monkeypatch.setattr(sys, "argv", ["agent_scores", "--backend", url])
        asyncio.run(script.main())
        assert "Forecasts that ended: 0" in capsys.readouterr().out

    async def unanswered(*args):
        raise RuntimeError("the backend has no daily price of SPY for 2026-12-23")

    monkeypatch.setattr(script.score, "catch_up", unanswered)
    asyncio.run(script.main())
    out = capsys.readouterr().out
    assert (
        "Nothing new measured: the backend has no daily price of SPY" in out
        and "Forecasts that ended" in out
    )


# ---- restart_algos.py


def an_algo(**change):
    return {
        "key": "orb",
        "running": True,
        "code_stale": ["a.py"],
        "run_env_stale": {},
        "owned": {},
        "protection": {},
    } | change


def test_restart_reads_answers_refusals_and_silence(server, nobody):
    be = load("restart_algos").Backend(server.url)
    assert be.call("GET", "/health")[1]["mode"] == "paper_trading"
    server.answers["/algos/orb/start"] = (400, {"success": False, "detail": "already running"})
    assert be.call("POST", "/algos/orb/start", {"sessions": ["RTH"]}) == (
        400,
        {"success": False, "detail": "already running"},
    )
    assert server.asked[-1][2] == {"sessions": ["RTH"]}
    server.answers["/x"] = (502, b"<html>")
    assert be.call("GET", "/x") == (502, None)
    server.answers["/y"] = b"<html>"
    assert be.call("GET", "/y") == (0, None)
    assert load("restart_algos").Backend(nobody).call("GET", "/health") == (0, None)


@pytest.mark.parametrize(
    ("answers", "says"),
    [
        ({"/algos/orb/stop": (400, {"detail": "not yours"})}, "stop refused (400): not yours"),
        ({"/algos/orb/stop": data(1)}, "still running"),
        (
            {
                "/algos/orb/stop": data(1),
                "/algos/": (503, None),
                "/algos/orb/start": (400, {"detail": "no"}),
            },
            "start refused (400): no",
        ),
        (
            {"/algos/orb/stop": data(1), "/algos/": (503, None), "/algos/orb/start": data(1)},
            "not running",
        ),
    ],
)
def test_restart_stops_at_what_went_wrong(server, answers, says):
    ra = load("restart_algos")
    server.answers |= {"/algos/": data([an_algo()])} | answers
    left = ra.restart(ra.Backend(server.url), "orb", an_algo(), sleep=lambda s: None)
    assert len(left) == 1 and says in left[0]


def test_restart_names_everything_still_wrong():
    ra = load("restart_algos")
    before = an_algo(owned={"KO": 5, "T": 3}, protection={"KO": {"status": "ok", "expected": True}})
    after = an_algo(
        run_env_stale={"X": 1},
        owned={"KO": 5},
        protection={"KO": {"status": "none", "expected": True}},
    )
    text = "; ".join(ra.problems_after(before, after))
    for part in (
        "code still stale: a.py",
        "run_env still stale: X",
        "no longer owns T",
        "stop not ok again on KO",
    ):
        assert part in text
    assert ra.problems_after(before, None) == ["not running"]


def test_restart_with_nothing_to_do(server, capsys):
    ra = load("restart_algos")
    server.answers |= {
        "/algos/": data([an_algo(code_stale=[])]),
        "/health": HEALTH | {"session": "EXT"},
    }
    assert ra.main(["--backend", server.url, "--stale", "--yes"]) == 0
    assert "nothing to restart" in capsys.readouterr().out
    assert [m for m, *_ in server.asked] == ["GET", "GET"]


# ---- fee_probe.py


@pytest.fixture
def probe(server, monkeypatch, tmp_path):
    script = load("fee_probe")
    script.excluded = tmp_path / "excluded.json"
    server.answers |= {
        "/algos/": data([]), "/positions/": data([]), "/watchlist/top-trade-rate": data({"symbols": []}),
        "/orders/executions": data([]),
        "/market/quote/KO": data({"symbol": "KO", "bid": 40.0, "ask": 40.02, "live": True}),
    }  # fmt: skip
    return script


def test_fee_probe_places_nothing_when_a_guard_fails_or_on_a_dry_run(server, run, probe):
    args = ("--backend", server.url, "--maker", "ko", "--excluded", probe.excluded)
    code, out = run(probe, *args, "--dry-run")
    assert code == 0 and "all guards pass" in out
    server.answers["/health"] = HEALTH | {"accounts": ["U1"], "mode": "live_trading"}
    code, out = run(probe, *args)
    assert code == 2 and "REFUSED" in out
    assert {m for m, *_ in server.asked} == {"GET"}


@pytest.mark.parametrize(
    "args", [(), ("--maker", "KO", "--shares", "501"), ("--maker", "KO", "--shares", "0")]
)
def test_fee_probe_wants_a_symbol_and_a_small_size(run, probe, args):
    with pytest.raises(SystemExit):
        run(probe, *args)


def test_fee_probe_reports_a_position_it_could_not_close(server, run, probe, monkeypatch):
    async def leg(*args):
        return None

    async def left(c, symbols, log):
        return ["KO"]

    async def fills(c, symbols):
        return []

    monkeypatch.setattr(probe, "maker_leg", leg)
    monkeypatch.setattr(probe, "end_flat", left)
    monkeypatch.setattr(probe, "probe_fills", fills)
    code, out = run(probe, "--backend", server.url, "--maker", "KO", "--excluded", probe.excluded)
    assert code == 1 and "NOT FLAT: KO" in out
