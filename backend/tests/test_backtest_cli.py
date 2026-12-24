"""``python -m backtest ...`` as the daily routines and the docs run it: every command starts, writes what the
next step reads, and answers a missing or a wrong input with a sentence instead of a traceback. The numbers
behind each have tests of their own."""

import json
import re
import sys
from datetime import date

import backtest.__main__ as cli
import httpx
import pytest
from backtest import columnar
from backtest.data import DataStore

DAY = date(2026, 12, 21)


@pytest.fixture
def run(monkeypatch, capsys):
    def call(*args):
        monkeypatch.setattr(sys, "argv", ["backtest", *map(str, args)])
        cli.main()
        return capsys.readouterr().out

    return call


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    """Made-up bars: three days of minutes and a year of daily bars for four symbols."""
    root = str(tmp_path_factory.mktemp("bars"))
    cli.fetch.generate(DataStore(root), ["TSLA", "SPY", "EFA", "BIL"], 3, DAY, say=lambda *_: None)
    return root


def fill(order, side, shares, price, minute, ref="algo:orb", **more):
    return {
        "execId": f"e{order}", "orderId": order, "orderRef": ref, "symbol": "TSLA", "secType": "STK", "side": side,
        "shares": shares, "price": price, "time": f"2026-12-21T1{minute // 60 + 5}:{minute % 60:02d}:00+00:00",
        "commission": 1.0, "realizedPNL": None if side == "BOT" else 5.0, "liquidity": "remove", **more,
    }  # fmt: skip


FILLS = [
    fill(1, "BOT", 10, 100.0, 5),
    fill(2, "SLD", 10, 101.0, 45),
    fill(3, "BOT", 1, 100.0, 50, ref="e2e:smoke"),
]


# ---- bars


def test_gen_and_info(run, tmp_path):
    run("gen", "--data", tmp_path, "--symbols", "aaa,bbb", "--days", 2, "--end", DAY)
    out = run("info", "--data", tmp_path)
    assert re.search(
        r"AAA\s+780 1-min bars, 2 day\(s\) 2026-12-18\.\.2026-12-21, \d+ daily bars", out
    )
    assert "BBB" in out
    assert "no bars in" in run("info", "--data", tmp_path / "none")


# ---- run, sweep, reconcile


def test_a_run_writes_its_results(run, data, tmp_path):
    out = run(
        "run",
        "orb",
        "--data",
        data,
        "--from",
        DAY,
        "--to",
        DAY,
        "--set",
        "SYMBOLS=['TSLA']",
        "--jobs",
        1,
        "--out",
        tmp_path,
    )
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["settings"]["fees"]["billed"] in ("fixed", "tiered") and "results in" in out
    assert (tmp_path / "trades.csv").exists() or summary["trades"] == 0


@pytest.mark.parametrize(
    ("args", "says"),
    [
        (("sweep", "orb"), "at least one --grid"),
        (("run", "orb", "--set", "NOVALUE"), "expected NAME=value, got 'NOVALUE'"),
        (("run", "orb", "--hours", "nine to four"), "--hours must look like 09:25-16:05"),
        (("run", "orb", "--from", "2030-01-01"), "no 1-minute bars in"),
        (("fetch",), "fetch needs --symbols"),
        (("fetch", "--index", "VIX"), "--index fetches daily bars only"),
        (("fetch", "--scans", "yesterday"), "--scans takes YYYY-MM-DD days"),
        (("daily", "hold:GONE"), "GONE"),
        (("daily", "ew:members", "--vs", "hold:SPY"), "ew:members needs --universe"),
    ],
)
def test_a_wrong_input_is_answered_with_a_sentence(run, data, tmp_path, args, says):
    out = ("--out", tmp_path) if args[0] in ("run", "sweep") else ()
    with pytest.raises(SystemExit) as stop:
        run(*args, "--data", data, *out)
    assert says in str(stop.value.code)


def test_reconcile_books_the_day_once_without_the_test_orders(run, data, tmp_path):
    """The after-close step: today's real fills next to the simulator's, added to the running tally."""
    (tmp_path / "fills.json").write_text(json.dumps(FILLS))
    (tmp_path / "excluded.json").write_text(json.dumps([{"execId": "e3", "reason": "smoke test"}]))
    tally = tmp_path / "tally.csv"
    args = ("reconcile", "orb", "--date", DAY, "--data", data, "--executions", tmp_path / "fills.json", "--tally", tally,
            "--executions-dir", tmp_path, "--set", "SYMBOLS=['TSLA']", "--json", tmp_path / "rows.json")  # fmt: skip
    out = run(*args)
    assert (
        "1 e2e test fill(s) left out" in out and "using the dashboard's pinned configuration" in out
    )
    real = [
        r["real"] for r in json.loads((tmp_path / "rows.json").read_text())["rows"] if r.get("real")
    ]
    assert [(t["symbol"], t["shares"]) for t in real] == [("TSLA", 10.0)]
    run(*args)  # the same day again replaces its row
    rows = tally.read_text().splitlines()
    assert len(rows) == 2 and rows[1].split(",")[:2] in (["orb", str(DAY)], [str(DAY), "orb"])


def test_reconcile_without_a_backend_answer_says_why(run, data, monkeypatch):
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *a, **k: httpx.Response(503, json={"success": False, "detail": "not connected"}),
    )
    with pytest.raises(SystemExit, match="/orders/executions: not connected"):
        run("reconcile", "orb", "--date", DAY, "--data", data, "--tally", "")


# ---- the scorecard


def test_scorecard_saves_the_day_and_reads_it_back(run, tmp_path, monkeypatch):
    monkeypatch.setattr(cli.scorecard, "today_ny", lambda: str(DAY))
    asked = []
    answers = {
        "/orders/executions": FILLS[:2],
        "/account/pnl": [
            {"account": "DU0", "dailyPnL": 8.0, "realizedPnL": 8.0, "unrealizedPnL": 0.0}
        ],
        "/account/profile": [
            {"tag": "NetLiquidation", "currency": "USD", "value": 1000.0, "account": "DU0"}
        ],
    }

    def get(url, **_):
        asked.append(url)
        path = url.removeprefix("http://b")
        return httpx.Response(
            200, json={"success": True, "data": answers[path]}, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(httpx, "get", get)
    out = run(
        "scorecard",
        "--executions-dir",
        tmp_path,
        "--backend",
        "http://b",
        "--json",
        tmp_path / "card.json",
    )
    assert f"saved {DAY}: 2 fills" in out and (tmp_path / f"{DAY}.json").exists()
    orb = next(r for r in json.loads((tmp_path / "card.json").read_text()) if r["algo"] == "orb")
    assert orb["trades"] == 1 and orb["net"] == pytest.approx(8.0)
    asked.clear()
    assert "orb" in run(
        "scorecard",
        "--executions-dir",
        tmp_path,
        "--window",
        5,
        "--date",
        DAY,
        "--json",
        tmp_path / "w.json",
    )
    assert asked == [] and json.loads((tmp_path / "w.json").read_text())["days"] == [str(DAY)]


def test_scorecard_goes_on_without_the_accounts_figure_but_not_without_fills(
    run, tmp_path, monkeypatch
):
    monkeypatch.setattr(cli.scorecard, "today_ny", lambda: str(DAY))

    def get(url, **_):
        if "/account/" in url:
            raise httpx.ConnectError("gone")
        return httpx.Response(
            200, json={"success": True, "data": FILLS[:2]}, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(httpx, "get", get)
    assert "saved" in run("scorecard", "--executions-dir", tmp_path, "--backend", "http://b")
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **_: httpx.Response(
            503, json={"success": False, "detail": "IB is not connected"}
        ),
    )
    with pytest.raises(SystemExit, match="IB is not connected"):
        run("scorecard", "--executions-dir", tmp_path, "--backend", "http://b")


# ---- daily strategies


def test_daily_compares_a_strategy_with_its_baselines(run, data, tmp_path):
    out = run(
        "daily",
        "mix:SPY=0.5,EFA=0.5",
        "--data",
        data,
        "--vs",
        "hold:SPY",
        "--split",
        "2026-06-01",
        "--json",
        tmp_path / "d.json",
    )
    got = json.loads((tmp_path / "d.json").read_text())
    assert set(got) == {"mix:SPY=0.5,EFA=0.5", "hold:SPY"}
    assert set(got["hold:SPY"]) >= {"all", "before split", "after split"}
    assert got["hold:SPY"]["all"]["days"] > 200 and "== after split" in out


def test_daily_against_the_factors(run, data, tmp_path):
    dates, _ = cli.daily.load_prices(DataStore(data), ["SPY"])
    names = ["date", *cli.factors.FACTORS, "rf"]
    rows = [
        dict(
            zip(
                names,
                [d, i % 7 - 3, i % 5 - 2, i % 3 - 1, i % 9 / 10, i % 4 / 10, i % 6 / 10, 0.01],
                strict=True,
            )
        )
        for i, d in enumerate(dates)
    ]
    table = tmp_path / "ff.csv"
    columnar.write_rows(str(table), names, rows)
    out = run(
        "daily", "hold:SPY", "--data", data, "--vs", "hold:EFA", "--factors", "--factor-file", table
    )
    assert "== factors, all" in out and "hold:SPY" in out.split("== factors, all")[1]


# ---- recordings that aren't there


@pytest.mark.parametrize("command", ["outages", "memory"])
def test_no_recording_is_a_sentence(run, tmp_path, command):
    with pytest.raises(SystemExit) as stop:
        run(command, "--dir", tmp_path)
    assert str(tmp_path) in str(stop.value.code)


def test_the_backup_plan_can_leave_the_account_out(run, monkeypatch, tmp_path):
    import backtest

    for folder in ("executions", "book"):
        (tmp_path / "backtest/data" / folder).mkdir(parents=True)
        (tmp_path / "backtest/data" / folder / "x").write_text("x")
    monkeypatch.setattr(backtest, "BACKEND_DIR", str(tmp_path))
    everything, public = run("data", "--plan"), run("data", "--plan", "--no-sensitive")
    assert "sensitive/" in everything and "sensitive/" not in public and "recordings/" in public


def test_a_sync_or_a_conversion_that_failed_ends_with_an_error(run, monkeypatch):
    from backtest import columnar, offsite

    done = {
        "pending": 1,
        "converted": 0,
        "rows": 0,
        "refused": [],
        "failed": ["x.csv"],
        "stopped": "",
    }
    monkeypatch.setattr(columnar, "convert_finished", lambda *a, **k: done)
    with pytest.raises(SystemExit) as stop:
        run("data", "--parquet")
    assert stop.value.code == 1
    done["failed"] = []
    assert "1 finished CSVs" in run("data", "--parquet", "--dry-run")
    monkeypatch.setattr(
        offsite, "run", lambda today, dry, sensitive: (dry, [f"sensitive {sensitive}"])
    )
    assert "sensitive False" in run("data", "--sync", "--dry-run", "--no-sensitive")
    with pytest.raises(SystemExit) as stop:
        run("data", "--sync")
    assert stop.value.code == 1


def test_a_bad_tick_day_ends_with_an_error(run, monkeypatch):
    from backtest import tickcheck

    for ok in (True, False):
        monkeypatch.setattr(
            tickcheck, "report", lambda days, root, syms, ok=ok: (f"{days} {syms}", ok)
        )
        if ok:
            assert "['2026-12-21'] ['SPY']" in run("tickcheck", DAY, "--symbols", "SPY")
        else:
            with pytest.raises(SystemExit) as stop:
                run("tickcheck", DAY)
            assert stop.value.code == 1


def test_the_exit_fetch_only_counts_when_asked_to(run, monkeypatch, tmp_path):
    monkeypatch.setattr(cli.exits, "fetch", lambda *a: pytest.fail("a dry run fetches nothing"))
    monkeypatch.setattr(cli.exits, "fetch_windows", lambda days, logs: days)
    monkeypatch.setattr(cli.exits, "fetch_requests", lambda windows: [1] * 11)
    assert "11 requests (~2 min)" in run(
        "exits", "fetch", "--days", DAY, "--dry", "--logs-dir", tmp_path
    )
