"""The operations scripts in scripts/: preflight, verify_backup, disk_report, restore_from_s3,
aws_bootstrap, rotate_logs, and the masking they share. No AWS, no IBKR: stubs and temp folders."""

import importlib.util
import json
import os
import re
import stat
import subprocess
import threading
import urllib.error
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from backtest import offsite
from backtest.redact import mask

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
TODAY = date(2026, 12, 2)
CFG = {"TICK_S3_BUCKET": "test-bucket", "AWS_PROFILE": "up", "AWS_REGION": "ca-central-1"}


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


preflight, verify_backup, disk_report = (
    load("preflight"),
    load("verify_backup"),
    load("disk_report"),
)


# --- masking -----------------------------------------------------------------------------------


def test_mask_hides_accounts_arns_keys_emails_webhooks_and_the_home_folder():
    home = os.path.expanduser("~")
    fake_key = "AKIA" + "ABCDEFGHIJKLMNOP"  # built, so a secret scanner does not flag the test
    text = (
        "User: arn:aws:iam::123456789012:user/up is not authorized; paper DU1234567; "
        f"key {fake_key}; me@example.com; https://discord.com/api/webhooks/1/abc; "
        f"{home}/proj; root 123456789012"
    )
    out = mask(text)
    for secret in (
        "123456789012",
        "DU1234567",
        fake_key,
        "me@example.com",
        "webhooks/1",
        home,
    ):
        assert secret not in out
    assert "[aws-account]" in out and "[account]" in out and "~/proj" in out


def test_mask_keeps_long_object_keys_but_hides_secret_like_strings():
    key = "recordings/data/book_ttr/2026-11-27/SOME-LONG-NAME_WITH_PARTS.csv"
    assert mask(f"missing: {key}") == f"missing: {key}"
    secret = (
        "wJalrXUtnFEMI" + "/K7MDENG/bPxRfiCYEXAMPLEKEY"
    )  # 40 chars of the shape of an AWS secret key
    assert len(secret) == 40 and secret not in mask(f"secret {secret} end")
    assert "[token]" in mask("sha " + "a1" * 25)


def test_the_sync_report_masks_error_text_and_hides_the_bucket(tmp_path):
    (tmp_path / "backtest/data/scans/2026-11-30").mkdir(parents=True)
    (tmp_path / "backtest/data/scans/2026-11-30/HOT.csv").write_text("x")

    def deny(cmd, **_):
        err = "User: arn:aws:iam::123456789012:user/up is not authorized on s3://test-bucket/x"
        return subprocess.CompletedProcess(cmd, 1, "", err)

    ok, lines = offsite.run(
        TODAY,
        backend=str(tmp_path),
        cfg=CFG,
        runner=deny,
        memory="",
        state_file=str(tmp_path / "s.json"),
    )
    text = "\n".join(lines)
    assert not ok and "FAILED" in text
    assert "123456789012" not in text and "test-bucket" not in text and "<bucket>" in text


# --- preflight ---------------------------------------------------------------------------------


def levels(rows):
    return [lvl for lvl, _ in rows]


def test_preflight_names_the_algos_that_run_old_code():
    """A process keeps the code it imported: 18 ran on 2026-12-24, ten of them older than the checkout."""
    rows = [
        {"key": "orb", "running": True, "code_stale": []},
        {"key": "ttr", "running": True, "code_stale": ["backend/algo/utils/client.py"]},
        {"key": "gap", "running": False, "code_stale": None},
    ]
    ran, old = preflight.check_algos(rows)
    assert ran == ("WARN", "2 running, not running: gap")
    assert old == ("WARN", "run older code than the checkout: ttr")
    assert levels(preflight.check_algos(rows[:1])) == ["OK"]


def serving(host, target="http://127.0.0.1:5173", tcp=None):
    """`tailscale serve status --json`."""
    web = {host: {"Handlers": {"/": {"Proxy": target}}}}
    return {"TCP": tcp or {host.rpartition(":")[2]: {"HTTPS": True}}, "Web": web}


def test_preflight_opens_the_dashboard_as_the_phone_does():
    phone = serving("mac.tail1234.ts.net:80", tcp={"80": {"HTTP": True}})
    asked, answers = [], {}

    def get(url):
        asked.append(url)
        return answers.get(url, 200)

    rows = preflight.check_dashboard(get, lambda: phone)
    assert levels(rows) == ["OK", "OK"]
    assert asked == [
        "http://127.0.0.1:5173/",
        "http://127.0.0.1:5173/api/health",
        "http://mac.tail1234.ts.net:80/api/health",
    ]
    for broken, says in ((502, "502"), (None, "no answer")):
        answers[asked[2]] = broken
        rows = preflight.check_dashboard(get, lambda: phone)
        assert levels(rows) == ["OK", "WARN"] and says in rows[1][1]
        assert "tail1234" not in str(rows)  # the output can be pasted: it doesn't name the tailnet


def test_preflight_says_when_the_dashboard_itself_is_down():
    def never():
        raise AssertionError("the phone's address needs no look then")

    page, api = "http://127.0.0.1:5173/", "http://127.0.0.1:5173/api/health"
    (row,) = preflight.check_dashboard({page: None, api: None}.get, never)
    assert row[0] == "WARN" and "nothing answers at http://127.0.0.1:5173" in row[1]
    (row,) = preflight.check_dashboard({page: 200, api: 502}.get, never)
    assert row == ("WARN", "dashboard: the page answers 200, the backend through it 502")
    (row,) = preflight.check_dashboard({page: 404, api: 200}.get, never)
    assert row[0] == "WARN" and "404" in row[1]


def test_preflight_finds_the_dashboards_tailscale_address():
    find = preflight.phone_addresses
    assert find({}) == [] and find({"Web": None}) == []
    assert find(serving("mac.t.ts.net:443")) == ["https://mac.t.ts.net:443"]
    assert find(serving("mac.t.ts.net:8443", "http://localhost:5173/")) == [
        "https://mac.t.ts.net:8443"
    ]
    assert (
        find(serving("mac.t.ts.net:443", "http://127.0.0.1:8000")) == []
    )  # something else is served
    assert find({"Web": {"mac.t.ts.net:443": {"Handlers": {"/": {"Text": "hello"}}}}}) == []


def test_preflight_asks_tailscale_and_does_without_it(monkeypatch, tmp_path):
    missing, broken, cli = (str(tmp_path / n) for n in ("missing", "broken", "tailscale"))
    Path(broken).write_text("#!/bin/sh\necho not running >&2; exit 1\n")
    Path(cli).write_text('#!/bin/sh\n[ "$*" = "serve status --json" ] && echo \'{"Web": {}}\'\n')
    for path in (broken, cli):
        os.chmod(path, 0o755)
    for names, want in (
        ((missing, broken, cli), {"Web": {}}),
        ((missing, broken), {}),
    ):
        monkeypatch.setattr(preflight, "TAILSCALE", names)
        assert preflight.tailscale_serve() == want


def test_preflight_reads_a_status_and_goes_nowhere_else(monkeypatch):
    """An error page is told from no answer. A redirect isn't followed and no proxy is used: whoever
    answers can't make this computer ask another address."""
    asked = []

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(int(self.path[1:4]))
            self.send_header("Location", "/200/elsewhere")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")  # nobody there
    try:
        assert [preflight.status_of(f"{base}/{n}") for n in (200, 502, 302)] == [200, 502, 302]
    finally:
        server.shutdown()
        server.server_close()
    assert asked == ["/200", "/502", "/302"]
    for nobody in (base, "http://a\r\nX: 1:80/", "http://127.0.0.1:port/", "https://127.0.0.1:9/"):
        assert preflight.status_of(nobody) is None


def test_preflight_asks_a_tailscale_address_by_https(monkeypatch):
    made = []

    class Link:
        def __init__(self, host, timeout):
            made.append((host, timeout))

        def request(self, method, path):
            made.append((method, path))

        def getresponse(self):
            return self

        status = 200

        def close(self):
            made.append("closed")

    monkeypatch.setattr(preflight.http.client, "HTTPSConnection", Link)
    assert preflight.status_of("https://mac.t.ts.net:443/api/health") == 200
    assert made == [("mac.t.ts.net:443", 10), ("GET", "/api/health"), "closed"]


def test_preflight_pricing_check_tells_fixed_from_tiered_fills():
    fixed = [
        {"permId": 1, "shares": 30, "commission": 1.0},
        {"permId": 2, "shares": 400, "commission": 2.0},
    ]
    tiered = [
        {"permId": 1, "shares": 30, "commission": 0.446},
        {"permId": 2, "shares": 400, "commission": 2.0},
    ]
    assert levels(preflight.check_pricing(fixed, "fixed")) == ["OK"]
    assert levels(preflight.check_pricing(tiered, "tiered")) == ["OK"]
    warn = preflight.check_pricing(fixed, "tiered")
    assert levels(warn) == ["WARN"] and "look fixed" in warn[0][1]
    assert levels(preflight.check_pricing([], "tiered")) == ["OK"]
    # a fixed sale also pays the SEC fee: $1.0196 on $951 sold is still fixed
    sale = [{"permId": 3, "shares": 17, "commission": 1.0196, "side": "SLD", "price": 55.94}]
    assert levels(preflight.check_pricing(sale, "fixed")) == ["OK"]
    # one share at $12: fixed caps it at 1% of the value, $0.12
    one = [{"permId": 4, "shares": 1, "commission": 0.12, "side": "BOT", "price": 12.0}]
    assert levels(preflight.check_pricing(one, "fixed")) == ["OK"]
    # partial fills of one order add up; option rows are left out
    parts = [
        {"permId": 7, "shares": 10, "commission": 0.5},
        {"permId": 7, "shares": 10, "commission": 0.5},
        {"permId": 8, "secType": "OPT", "shares": 1, "commission": 0.2},
    ]
    assert levels(preflight.check_pricing(parts, "fixed")) == ["OK"]


def test_preflight_pricing_leaves_out_orders_billed_nothing():
    # 12-18: 188 fixed orders and two LVHI fills billed $0.00 read as "look tiered"
    fixed = [
        {"permId": 1, "shares": 30, "commission": 1.0},
        {"permId": 2, "shares": 35, "commission": 0.0, "side": "SLD", "price": 41.65},
        {"permId": 3, "shares": 35, "commission": 0.0, "side": "BOT", "price": 41.65},
    ]
    out = preflight.check_pricing(fixed, "fixed")
    assert levels(out) == ["OK"]
    assert "1 orders agree (2 order(s) billed $0 left out)" in out[0][1]


def test_preflight_pricing_warns_when_many_orders_are_billed_nothing():
    def day(paid, free):
        return [
            {"permId": i, "shares": 30, "commission": 1.0 if i < paid else 0.0}
            for i in range(paid + free)
        ]

    assert levels(preflight.check_pricing(day(188, 2), "fixed")) == ["OK"]  # 12-18
    assert levels(preflight.check_pricing(day(196, 4), "fixed")) == ["OK"]  # 2% of 200
    for paid, free in ((195, 5), (7, 3)):
        out = preflight.check_pricing(day(paid, free), "fixed")
        assert levels(out) == ["OK", "WARN"]  # the rest is still compared
        assert f"{free} of the last saved day's {paid + free} orders billed $0" in out[1][1]
    # nothing but $0 orders: never a silent OK, however few
    assert levels(preflight.check_pricing(day(0, 1), "fixed")) == ["WARN"]
    assert levels(preflight.check_pricing(day(0, 190), "tiered")) == ["WARN"]


def test_preflight_names_why_ib_refused_the_connection():
    h = {
        "mode": "paper_trading",
        "accounts": [],
        "ib_connected": False,
        "connect_error": {
            "code": 10141,
            "message": "x",
            "hint": "accept the paper-trading disclaimer in TWS",
        },
    }
    row = next(r for r in preflight.check_health(h) if "IB connected" in r[1])
    assert row[0] == "FAIL" and "10141" in row[1] and "disclaimer" in row[1]
    # a refused socket has no IB code: its reason without an "IB error None"
    h["connect_error"] = {
        "code": None,
        "message": "ConnectionRefusedError",
        "hint": "waiting for a login",
    }
    row = next(r for r in preflight.check_health(h) if "IB connected" in r[1])
    assert row[1] == "IB connected: False : waiting for a login"


def test_preflight_reports_the_maker_taker_mix_once_fills_carry_it():
    fills = [
        {"permId": 1, "shares": 30, "commission": 0.30, "liquidity": "add"},
        {"permId": 2, "shares": 400, "commission": 2.6, "liquidity": "remove"},
        {"permId": 3, "shares": 50, "commission": 0.5, "liquidity": "remove"},
        {"permId": 4, "shares": 1, "secType": "OPT", "commission": 0.7, "liquidity": "add"},
    ]
    out = preflight.check_pricing(fills, "tiered")
    assert levels(out)[:2] == ["OK", "OK"]
    assert "1 of 3 stock fills added liquidity" in out[1][1] and "2 removed" in out[1][1]
    assert "tiered model: 3 orders" in out[2][1]


def test_preflight_checks_tiered_charges_against_the_fee_model():
    from app.core.orders import costs

    fills = [
        {
            "permId": 1,
            "symbol": "AAA",
            "shares": 50,
            "price": 30.0,
            "side": "BOT",
            "liquidity": "remove",
        },
        {
            "permId": 2,
            "symbol": "AAA",
            "shares": 50,
            "price": 30.2,
            "side": "SLD",
            "liquidity": "add",
        },
        {
            "permId": 3,
            "symbol": "BBB",
            "shares": 300,
            "price": 8.0,
            "side": "BOT",
            "liquidity": "remove",
        },
    ]
    for f in fills:  # charged exactly what the model says
        f["commission"] = round(costs.order_cost([f], "tiered"), 4)
    out = preflight.check_pricing(fills, "tiered")
    assert levels(out) == ["OK", "OK", "OK"]
    assert "tiered model: 3 orders" in out[2][1] and "3 within 1 cent" in out[2][1]
    # IB charges twice the model on the big order: the day is 20%+ off -> WARN, naming it
    fills[2]["commission"] *= 2
    row = preflight.check_pricing(fills, "tiered")[2]
    assert row[0] == "WARN" and "worst BBB 300 sh" in row[1] and "costs.py" in row[1]
    # a fixed day gets no model line
    fixed = [dict(f, commission=round(costs.order_cost([f], "fixed"), 4)) for f in fills]
    assert len(preflight.check_pricing(fixed, "fixed")) == 2


def test_preflight_fails_on_a_tws_too_old_for_include_early(monkeypatch):
    """ib_async refuses an order with includeEarly on a TWS below 10.53 (server version 228)
    before sending it: every overnight order 20:00-21:00 ET would fail."""
    good = {"mode": "paper_trading", "accounts": ["DU1"], "ib_connected": True}

    def row(version):
        return next(
            r
            for r in preflight.check_health({**good, "server_version": version})
            if "server version" in r[1]
        )

    assert row(228)[0] == "OK" and row(229)[0] == "OK"
    assert row(227)[0] == "FAIL" and "IB_INCLUDE_EARLY=0" in row(227)[1]
    monkeypatch.setattr(preflight, "EARLY_ENABLED", False)
    assert row(227)[0] == "WARN"  # the flag is off: nothing sends it
    assert not any("server version" in r[1] for r in preflight.check_health(good))  # disconnected


def test_preflight_fails_on_anything_but_a_paper_du_account_with_ib_connected():
    good = {
        "mode": "paper_trading",
        "accounts": ["DU1"],
        "ib_connected": True,
        "market_data": {"live": True},
    }
    assert levels(preflight.check_health(good)) == ["OK", "OK", "OK"]
    assert preflight.check_health({**good, "mode": "live_trading"})[0][0] == "FAIL"
    assert preflight.check_health({**good, "accounts": ["U1"]})[0][0] == "FAIL"
    assert preflight.check_health({**good, "ib_connected": False})[1][0] == "FAIL"
    assert (
        preflight.check_health({**good, "market_data": {"live": False, "blocked": ["quotes"]}})[2][
            0
        ]
        == "WARN"
    )


def test_preflight_algos_lists_what_is_down_stale_or_needs_a_restart():
    rows = [
        {"key": "a", "running": True},
        {"key": "b", "running": False, "stage": "paper"},
        {"key": "old", "running": False, "stage": "retired"},
        {"key": "c", "running": True, "run_env_stale": {"X": {}}, "recording": {"stale": True}},
    ]
    out = dict(preflight.check_algos(rows))
    assert "WARN" in levels(preflight.check_algos(rows))
    texts = " | ".join(t for _, t in preflight.check_algos(rows))
    assert (
        "not running: b" in texts
        and "old" not in texts
        and "restart to apply" in texts
        and "quiet" in texts
    )
    assert out  # non-empty


def test_preflight_disk_levels():
    assert preflight.check_disk(50, 10)[0][0] == "OK"
    assert preflight.check_disk(8, 10)[0][0] == "WARN"
    assert preflight.check_disk(2, 10)[0][0] == "FAIL"


def test_preflight_aws_flags_root_and_missing_settings():
    assert preflight.check_aws({})[0][0] == "WARN"

    def runner_root(args):
        return 0, "arn:aws:iam::123456789012:root"

    rows = preflight.check_aws(CFG, runner_root)
    assert rows[0][0] == "FAIL" and rows[-1][0] == "WARN"

    def runner_ok(args):
        return 0, "arn:aws:iam::123456789012:user/up"

    assert levels(preflight.check_aws(CFG, runner_ok)) == ["OK"]


def test_preflight_last_sync_reads_the_newest_after_close_folder(tmp_path):
    d = tmp_path / "backtest/results/after_close/2026-12-01"
    d.mkdir(parents=True)
    (d / "s3_sync.txt").write_text("ok: a -> b\nFAILED (1): x -> y\n")
    (d / "ticks_close.txt").write_text("2 tick files converted\nok: a -> b\n")
    rows = preflight.check_last_sync(str(tmp_path), TODAY)
    assert rows[0][0] == "WARN" and "FAILED" in rows[0][1] and rows[1][0] == "OK"
    assert preflight.check_last_sync(str(tmp_path / "none"), TODAY)[0][0] == "WARN"


def test_preflight_last_sync_takes_the_newest_sync_run_of_either_routine(tmp_path):
    base = tmp_path / "backtest/results/after_close"
    (base / "2026-12-18").mkdir(parents=True)
    (base / "2026-12-18/s3_sync.txt").write_text("ok: a -> b\nFAILED (1): x -> y\n")
    (base / "2026-12-20").mkdir()  # a weekend: the tick close synced everything, cleanly
    (base / "2026-12-20/ticks_close.txt").write_text("converted\nunchanged: c\nok: a -> b\n")
    rows = preflight.check_last_sync(str(tmp_path), date(2026, 12, 20))
    assert levels(rows) == ["OK", "OK"]
    assert rows[0][1].startswith("S3 sync, newest run: ticks_close.txt of 2026-12-20")
    # a retry by hand after the after-close counts too, and a tick close without a sync doesn't
    (base / "2026-12-20/ticks_close.txt").write_text("converted\n")
    (base / "2026-12-18/s3_sync_retry.txt").write_text("ok: x -> y\n")
    rows = preflight.check_last_sync(str(tmp_path), date(2026, 12, 20))
    assert rows[0] == (
        "OK",
        "S3 sync, newest run: s3_sync_retry.txt of 2026-12-18 (2 d ago), no failures",
    )


def test_preflight_last_sync_warns_on_a_skipped_sync_anywhere_in_the_file(tmp_path):
    base = tmp_path / "backtest/results/after_close"
    (base / "2026-12-18").mkdir(parents=True)
    (base / "2026-12-18/s3_sync.txt").write_text("ok: a -> b\n")
    (base / "2026-12-20").mkdir()
    close = base / "2026-12-20/ticks_close.txt"
    # the tick close writes its own lines first, then the sync's
    close.write_text("4 tick files converted\nskipped: TICK_S3_BUCKET not set (.env)\n")
    rows = preflight.check_last_sync(str(tmp_path), date(2026, 12, 20))
    assert levels(rows) == ["WARN", "WARN"]
    assert "2026-12-20: skipped: TICK_S3_BUCKET not set" in rows[0][1]
    # an empty set in a normal run is not a skipped sync, first line or not
    for text in (
        "4 converted\nskipped (nothing to archive): x\nok: a -> b\n",
        "skipped (nothing to archive): x\nok: a -> b\n",
    ):
        close.write_text(text)
        rows = preflight.check_last_sync(str(tmp_path), date(2026, 12, 20))
        assert levels(rows) == ["OK", "OK"]


def test_preflight_reads_the_newest_tickcheck(tmp_path):
    assert preflight.check_last_tickcheck(str(tmp_path)) == []  # no tick day checked yet
    base = tmp_path / "backtest/results/after_close"
    (base / "2026-11-30").mkdir(parents=True)
    (base / "2026-11-30/tickcheck.txt").write_text(
        "2026-11-30 SPY: WARN (quotes 9)\n  [WARN] repeats: 3 quote rows repeated\nexit 0\n"
    )
    rows = preflight.check_last_tickcheck(str(tmp_path))
    assert levels(rows) == ["OK"] and "1 WARN" in rows[0][1]
    (base / "2026-12-01").mkdir()  # a newer day without a tick folder has no tickcheck.txt
    (base / "2026-12-02").mkdir()
    (base / "2026-12-02/tickcheck.txt").write_text(
        "2026-12-02 SPY: FAIL (quotes 9)\n  [FAIL] coverage: first quote 10:41\nexit 1\n"
    )
    rows = preflight.check_last_tickcheck(str(tmp_path))
    assert levels(rows) == ["WARN"] and "2026-12-02" in rows[0][1] and "coverage" in rows[0][1]
    (base / "2026-12-02/tickcheck.txt").write_text("Traceback ...\n")  # crashed: no exit line
    assert levels(preflight.check_last_tickcheck(str(tmp_path))) == ["WARN"]


# --- verify_backup -----------------------------------------------------------------------------


def _tree(tmp_path):
    for rel in (
        "backtest/data/ticks/2026-11-30/SPY_quotes.parquet",
        "backtest/data/ticks/2026-11-30/SPY_trades.csv",  # an unconverted CSV is never expected
        "backtest/data/ticks/2026-12-02/SPY_quotes.csv",  # today
        "backtest/data/dm_x/a.csv",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("xx")
    return str(tmp_path)


def test_verify_backup_reports_missing_files_and_missing_archives(tmp_path):
    from backtest import datasets

    backend = _tree(tmp_path)
    plan = datasets.backup_plan(backend)
    have = {"recordings/data/ticks/2026-11-30/SPY_quotes.parquet": (2, "2026-12-01T00:00:00Z")}
    lines, problems = verify_backup.verify(
        plan,
        backend,
        CFG,
        TODAY,
        lister=lambda cfg, prefix: have if prefix.startswith("recordings") else {},
    )
    text = "\n".join(lines)
    assert "recordings/data/ticks: 1/1 files in the bucket" in text
    assert "SPY_trades.csv" not in text and "2026-12-02" not in text
    assert problems == 1 and "market/dm_x.tar.gz: not in the bucket" in text


def test_verify_backup_all_present_and_size_differences(tmp_path):
    from backtest import datasets

    backend = _tree(tmp_path)
    plan = datasets.backup_plan(backend)
    have = {
        "recordings/data/ticks/2026-11-30/SPY_quotes.parquet": (5, "2026-12-01T00:00:00Z"),
        "market/dm_x.tar.gz": (100, "2026-12-01T00:00:00Z"),
    }
    lines, problems = verify_backup.verify(
        plan,
        backend,
        CFG,
        TODAY,
        lister=lambda cfg, prefix: {k: v for k, v in have.items() if k.startswith(prefix)},
    )
    assert problems == 0 and any("differ in size" in line for line in lines)


def test_verify_backup_lists_with_the_profile_and_parses_the_answer():
    seen = []

    def runner(cmd, **_):
        seen.append(cmd)
        out = json.dumps(
            {"Contents": [{"Key": "k", "Size": 3, "LastModified": "2026-12-01T00:00:00+00:00"}]}
        )
        return subprocess.CompletedProcess(cmd, 0, out, "")

    assert verify_backup.list_prefix(CFG, "recordings/", runner) == {
        "k": (3, "2026-12-01T00:00:00+00:00")
    }
    assert "--profile" in seen[0] and "up" in seen[0]
    empty = lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, "", "")  # noqa: E731
    assert verify_backup.list_prefix(CFG, "x/", empty) == {}


# --- disk_report -------------------------------------------------------------------------------


def test_disk_report_growth_and_days_left(tmp_path):
    for day, n in (("2026-11-30", 1000), ("2026-12-01", 3000), ("notaday", 9)):
        d = tmp_path / "ticks" / day
        d.mkdir(parents=True)
        (d / "f").write_bytes(b"x" * n)
    assert disk_report.daily_growth([str(tmp_path / "ticks")], 10) == 2000
    assert disk_report.daily_growth([str(tmp_path / "ticks")], 1) == 3000
    assert disk_report.days_left(10_000, 2000) == 5
    assert disk_report.days_left(10_000, 0) is None


# --- shell scripts, with a stub `aws` on PATH ---------------------------------------------------


@pytest.fixture
def stub(tmp_path):
    """A fake `aws`: logs its arguments; sts answers $STUB_ARN, head-bucket and get-user fail."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "aws.log"
    script = bindir / "aws"
    script.write_text(
        '#!/bin/bash\necho "$@" >> "$STUB_LOG"\n'
        'case "$*" in\n'
        '  *sts*) echo "$STUB_ARN";;\n'
        '  *head-bucket*|*"iam get-user"*) exit 1;;\n'
        '  *list-objects-v2*) echo "market/a.tar.gz";;\n'
        "esac\nexit 0\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "STUB_LOG": str(log),
        "STUB_ARN": "arn:aws:iam::123456789012:user/admin",
    }
    return env, log


def sh(name, *args, env):
    return subprocess.run(
        ["bash", str(SCRIPTS / name), *args], capture_output=True, text=True, env=env
    )


def test_restore_dry_run_syncs_each_tier_into_dest_and_never_into_the_repo(stub, tmp_path):
    env, log = stub
    dest = tmp_path / "restore"
    r = sh(
        "restore_from_s3.sh",
        "--dest",
        str(dest),
        "--profile",
        "admin",
        "--bucket",
        "test-bucket",
        "--region",
        "r",
        "--dry-run",
        env=env,
    )
    calls = log.read_text()
    assert r.returncode == 0, r.stderr
    assert "s3 sync s3://test-bucket/recordings/data/" in calls and "--dryrun" in calls
    assert "s3://test-bucket/sensitive/memory/" in calls
    assert (
        "test-bucket" not in r.stdout and "<bucket>" in r.stdout
    )  # the screen never shows the bucket
    assert "tar xz" not in calls  # dry run extracts nothing
    repo = Path(__file__).resolve().parents[3]
    bad = sh(
        "restore_from_s3.sh",
        "--dest",
        str(repo / "backend/backtest/data"),
        "--profile",
        "a",
        "--bucket",
        "b",
        "--region",
        "r",
        env=env,
    )
    assert bad.returncode == 2 and "refusing" in bad.stderr
    assert sh("restore_from_s3.sh", "--dest", str(dest), env=env).returncode == 2  # no profile


def test_aws_bootstrap_prints_by_default_and_refuses_root(stub):
    env, log = stub
    r = sh(
        "aws_bootstrap.sh",
        "--bucket",
        "test-bucket",
        "--region",
        "ca-central-1",
        "--profile",
        "admin",
        env=env,
    )
    assert r.returncode == 0 and "printing only" in r.stdout
    assert "create-bucket" in r.stdout and "LocationConstraint=ca-central-1" in r.stdout
    assert (
        "put-user-policy" in r.stdout
        and "create-access-key" in r.stdout
        and "test-bucket" not in r.stdout
    )
    calls = log.read_text()
    assert (
        "create-bucket" not in calls and "put-user-policy" not in calls
    )  # nothing changed without --apply
    applied = sh(
        "aws_bootstrap.sh",
        "--bucket",
        "test-bucket",
        "--region",
        "ca-central-1",
        "--profile",
        "admin",
        "--apply",
        env=env,
    )
    assert (
        applied.returncode == 0
        and "create-bucket" in log.read_text()
        and "put-user-policy" in log.read_text()
    )
    assert (
        "create-access-key --user-name" in applied.stdout
        and "create-access-key" not in log.read_text()
    )
    root = sh(
        "aws_bootstrap.sh",
        "--bucket",
        "b",
        "--region",
        "r",
        "--profile",
        "x",
        env={**env, "STUB_ARN": "arn:aws:iam::123456789012:root"},
    )
    assert root.returncode == 1 and "ROOT" in root.stderr


def test_rotate_logs_gzips_and_empties_big_logs_and_keeps_the_newest_archives(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "backend.log").write_bytes(b"x" * 2_200_000)
    (logs / "frontend.log").write_bytes(b"y" * 10)
    for i in range(4):
        (logs / f"backend.log.2026010{i}-000000.gz").write_bytes(b"old")
        os.utime(logs / f"backend.log.2026010{i}-000000.gz", (1000 + i, 1000 + i))
    env = {**os.environ, "LOG_DIR": str(logs), "MAX_MB": "2", "KEEP": "2"}
    dry = sh("rotate_logs.sh", "--dry-run", env=env)
    assert "rotate backend.log" in dry.stdout and (logs / "backend.log").stat().st_size == 2_200_000
    r = sh("rotate_logs.sh", env=env)
    assert r.returncode == 0 and (logs / "backend.log").stat().st_size == 0
    assert (logs / "frontend.log").stat().st_size == 10
    assert len(list(logs.glob("backend.log.*.gz"))) == 2  # the new archive and the newest old one


# --- after_close.sh ----------------------------------------------------------------------------


def _step(text: str, needle: str) -> tuple[int, str, str]:
    """(where, first line, the command with its continuation lines) of the step running ``needle``."""
    line = next(x for x in text.splitlines() if needle in x)
    i = text.index(line)
    end = i
    while True:
        end = text.index("\n", end) + 1
        if not text[:end].rstrip("\n").endswith("\\"):
            return i, line, text[i:end]


def test_after_close_reconciles_from_the_saved_fills():
    """Each reconcile reads the fills the scorecard saved: from the backend, a past day (``after_close.sh
    DAY``) would reconcile 0 real trades, since IB keeps only today's (12-04: ttr's 12-02 / 12-03 rows)."""
    text = (Path(__file__).resolve().parents[3] / "scripts/after_close.sh").read_text()
    for algo in ("orb", "top_trade_rate", "gap_continuation"):
        _, _, step = _step(text, f"reconcile {algo} ")
        assert "--executions backtest/data/executions/$DAY.json" in step, algo
    assert text.index("backtest scorecard") < text.index(
        "reconcile orb "
    )  # the fills are saved first


def test_after_close_reconciles_ttr_on_its_recorded_books_after_fetching_its_bars():
    """top_trade_rate's daily reconcile replays the books it read (book_ttr) and the recorded scans:
    without them the simulator matched 10 of 130 real trades over 12-02..12-04, with them 41."""
    text = (Path(__file__).resolve().parents[3] / "scripts/after_close.sh").read_text()
    i, line, step = _step(text, "reconcile top_trade_rate ")
    assert (
        "--books-dir backtest/data/book_ttr" in step and "--scans-dir backtest/data/scans" in step
    )
    assert "--data backtest/data/ttr_dyn" in step and "SKIP_RECONCILE" in line
    assert text.index("--data backtest/data/ttr_dyn > $OUT/fetch_ttr_dyn.txt") < i  # its bars first


def test_after_close_reconciles_gap_on_the_recorded_scans_bars_after_fetching_them():
    """gap_continuation's universe is the recorded gap scans: its daily reconcile replays them on the bars
    fetched for every scanned name (12-07: 5 of 5 real trades matched, sim -281.05 vs real -258.76)."""
    text = (Path(__file__).resolve().parents[3] / "scripts/after_close.sh").read_text()
    i, line, step = _step(text, "reconcile gap_continuation ")
    assert "--data backtest/data/scans_bars" in step and "--scans-dir backtest/data/scans" in step
    assert "SKIP_RECONCILE" in line and "> $OUT/reconcile_gap.txt" in step
    assert (
        text.index("--data backtest/data/scans_bars > $OUT/fetch_scans.txt") < i
    )  # its bars first
    assert i < text.index("> $OUT/DONE.txt")


def test_after_close_saves_the_markout_quotes_after_ttrs_windows_then_reports():
    """IB's 5-second bars are fetched per saved order; after `exits fetch`, so ttr's windows come from ttr_5s."""
    text = (Path(__file__).resolve().parents[3] / "scripts/after_close.sh").read_text()
    i, line, _ = _step(text, "markout fetch --days $DAY")
    assert "SKIP_FETCH" in line and "> $OUT/fetch_markout_5s.txt" in line
    assert (
        text.index("exits fetch --days $DAY")
        < i
        < text.index("backtest markout --days $DAY > $OUT/markout.txt")
    )
    assert text.index("backtest markout --days $DAY") < text.index("> $OUT/DONE.txt")


def test_preflight_fails_while_the_portfolio_misses_held_positions():
    good = {
        "mode": "paper_trading",
        "accounts": ["DU1"],
        "ib_connected": True,
        "market_data": {"live": True},
    }
    synced = {**good, "portfolio": {"synced": True, "missing": [], "missing_s": 0.0, "resyncs": 0}}
    assert levels(preflight.check_health(synced)) == ["OK", "OK", "OK", "OK"]
    gap = {
        **good,
        "portfolio": {"synced": False, "missing": ["EFA"], "missing_s": 120.0, "resyncs": 2},
    }
    row = next(r for r in preflight.check_health(gap) if "portfolio" in r[1])
    assert row[0] == "FAIL" and "EFA" in row[1] and "120.0 s" in row[1]


def test_tick_close_converts_finished_data_to_parquet_before_the_upload(tmp_path):
    """The recorders' finished days must be Parquet before `data --sync`, or S3 gets them as CSV."""
    import shutil

    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "backend" / "backtest" / "results").mkdir(parents=True)
    (root / ".venv" / "bin").mkdir(parents=True)
    shutil.copy(SCRIPTS / "tick_close.sh", root / "scripts" / "tick_close.sh")
    calls = tmp_path / "calls.txt"
    py = root / ".venv" / "bin" / "python"
    py.write_text(f'#!/bin/sh\necho "$*" >> {calls}\n')
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    shell = (
        shutil.which("zsh") or "bash"
    )  # the script is zsh; CI's runner has bash only and the script runs in both
    r = subprocess.run(
        [shell, str(root / "scripts" / "tick_close.sh")], capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr
    lines = calls.read_text().splitlines()
    parquet = [i for i, c in enumerate(lines) if c == "-m backtest data --parquet"]
    sync = [i for i, c in enumerate(lines) if c == "-m backtest data --sync"]
    assert parquet and sync and parquet[0] < sync[0], lines
    out = (
        next((root / "backend" / "backtest" / "results" / "after_close").iterdir())
        / "ticks_close.txt"
    )
    assert "data --parquet exit 0" in out.read_text()


def test_preflight_warns_when_an_owner_loses_its_stop_quotes():
    """Only a drop against the owner's own past counts: ORB never has a stop quote (no warning),
    top trade rate always has one, and a day where most of its stop fills lost it warns (12-08)."""

    def stop(owner, quoted):
        return {"orderRef": owner, "stopOrderType": "STP", "stopBid": 9.9 if quoted else None}

    usual = [stop("algo:ttr", True)] * 5 + [stop("algo:orb", False)] * 2
    days = [("2026-12-07", usual), ("2026-12-09", usual)]
    [(level, _)] = preflight.check_stop_quotes([*days, ("2026-12-10", usual)])
    assert level == preflight.OK
    bad = [stop("algo:ttr", False)] * 4 + [stop("algo:ttr", True)] + [stop("algo:orb", False)] * 3
    [(level, text)] = preflight.check_stop_quotes([*days, ("2026-12-10", bad)])
    assert level == preflight.WARN and "algo:ttr 4 of 5" in text and "orb" not in text


def test_preflight_asks_for_the_open_order_list_itself():
    def silent(url):
        assert url == "http://b/orders/open"
        raise urllib.error.HTTPError(url, 504, "Gateway Timeout", None, None)

    [(level, text)] = preflight.check_open_orders("http://b", silent)
    assert level == preflight.FAIL and "504" in text
    assert preflight.check_open_orders("http://b", lambda url: {}) == [
        (preflight.OK, "TWS answers the open-order list")
    ]


def test_after_close_finds_every_script_it_runs():
    """It works from backend/, so a script named without $ROOT isn't found: the trade review
    failed that way on 12-30."""
    root = Path(__file__).resolve().parents[3]
    lines = (root / "scripts" / "after_close.sh").read_text().splitlines()
    code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    named = re.findall(r"(\$ROOT/)?\bscripts/(\w+\.(?:py|sh))", code)
    assert named
    assert [name for prefix, name in named if not prefix] == []
    assert [name for _, name in named if not (root / "scripts" / name).exists()] == []
