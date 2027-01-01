"""The /backtests dashboard API: result folders on disk, the bars behind a
trade, and launching the backtest command."""

import json
import time
from datetime import date, datetime, timedelta

import pytest
from backtest import columnar
from backtest.bars import DataStore
from backtest.sources import fetch

from app.services.algos.backtest_service import BacktestService
from conftest import api_request

DAY = date(2026, 11, 13)
TRADES = """\
symbol,side,shares,entry_time,exit_time,entry_price,exit_price,pnl,fees,exit_type,minutes,ref
AAA,long,100,2026-11-13T14:40:00+00:00,2026-11-13T15:10:00+00:00,10.0,10.5,48.0,2.0,TRAIL,30.0,algo:orb
BBB,short,50,2026-11-13T16:00:00+00:00,,20.0,0.0,-5.0,1.0,OPEN,0.0,algo:orb
"""


@pytest.fixture
def service(tmp_path, monkeypatch):
    store = DataStore(str(tmp_path / "data"))
    fetch.generate(store, ["AAA", "BBB", "CCC", "DDD"], 2, DAY, seed=3, say=lambda _: None)
    service = BacktestService(results_dir=str(tmp_path / "results"), data_dir=store.root)
    monkeypatch.setattr("app.api.backtests.backtest_service", service)
    return service


def write_run(service, name="orb_run_20261114_101500"):
    path = service.results_dir + "/" + name
    import os

    os.makedirs(path)
    summary = {
        "algo": "orb",
        "overrides": {"sim.edge": 0.2},
        "trades": 1,
        "win_rate": 1.0,
        "net_pnl": 48.0,
        "profit_factor": None,
        "max_drawdown": 0.0,
        "sharpe": None,
        "daily_pnl": {"2026-11-13": 48.0},
    }
    with open(path + "/summary.json", "w") as f:
        json.dump(summary, f)
    with open(path + "/trades.csv", "w") as f:
        f.write(TRADES)
    return name


def test_overview_lists_runs_algos_and_data(service):
    assert api_request("GET", "/backtests/").json()["data"]["runs"] == []
    name = write_run(service)
    data = api_request("GET", "/backtests/").json()["data"]
    (run,) = data["runs"]
    assert run["id"] == name and run["kind"] == "run" and run["algo"] == "orb"
    assert run["status"] == "done" and run["source"] == "cli"
    assert run["started"] == "2026-11-14T10:15:00"
    assert run["from"] == run["to"] == "2026-11-13"
    assert run["headline"]["net_pnl"] == 48.0
    assert {"key": "soxl_soxs", "multi_day": True} in data["algos"]
    assert data["data"]["symbols"] == ["AAA", "BBB", "CCC", "DDD"]
    assert data["data"]["last_day"] == "2026-11-13"
    assert data["data"]["extended_hours"] is False


def test_data_info_flags_extended_hours_bars(tmp_path):
    folder = tmp_path / "data" / "1min"
    folder.mkdir(parents=True)
    head = "date,open,high,low,close,volume\n"
    (folder / "RTH.csv").write_text(head + "2026-11-13 09:30:00-05:00,1,1,1,1,10\n")
    columnar.convert_in_place(str(folder / "RTH.csv"))
    service = BacktestService(results_dir=str(tmp_path / "r"), data_dir=str(tmp_path / "data"))
    assert service.data_info()["extended_hours"] is False
    (folder / "EXT.csv").write_text(head + "2026-11-13 04:00:00-05:00,1,1,1,1,10\n")
    columnar.convert_in_place(str(folder / "EXT.csv"))
    assert service.data_info()["extended_hours"] is True


def test_run_detail_parses_trades(service):
    name = write_run(service)
    detail = api_request("GET", f"/backtests/{name}").json()["data"]
    closed, still_open = detail["trades"]
    assert closed["pnl"] == 48.0 and closed["shares"] == 100.0 and closed["exit_type"] == "TRAIL"
    assert still_open["exit_type"] == "OPEN" and still_open["exit_time"] == ""
    assert detail["summary"]["daily_pnl"] == {"2026-11-13": 48.0}
    assert api_request("GET", "/backtests/nope").status_code == 404


def test_sweep_detail_is_ranked_rows(service, tmp_path):
    import os

    path = os.path.join(service.results_dir, "orb_sweep_20261114_120000")
    os.makedirs(path)
    rows = [
        {
            "params": {"X": v},
            "summary": {"net_pnl": pnl, "trades": 3, "daily_pnl": {}},
            "errors": [],
        }
        for v, pnl in ((2, 30.0), (1, -4.0))
    ]
    with open(os.path.join(path, "sweep.json"), "w") as f:
        json.dump({"algo": "orb", "fixed": {}, "rows": rows}, f)
    detail = api_request("GET", "/backtests/orb_sweep_20261114_120000").json()["data"]
    assert detail["kind"] == "sweep" and detail["params"] == ["X"] and detail["combos"] == 2
    assert [r["summary"]["net_pnl"] for r in detail["rows"]] == [30.0, -4.0]
    assert "daily_pnl" not in detail["rows"][0]["summary"]


def test_bars_window_and_merging(service, monkeypatch):
    params = {"start": "2026-11-13T09:30:00", "end": "2026-11-13T10:30:00"}
    data = api_request("GET", "/backtests/bars/aaa", params=params).json()["data"]
    assert data["minutes"] == 1 and len(data["bars"]) == 60
    monkeypatch.setattr("app.services.algos.backtest_service.MAX_BARS", 20)
    merged = api_request("GET", "/backtests/bars/AAA", params=params).json()["data"]
    assert merged["minutes"] == 3 and len(merged["bars"]) == 20
    assert merged["bars"][0][1] == data["bars"][0][1]  # open of the first minute
    assert merged["bars"][0][4] == data["bars"][2][4]  # close of the third
    assert merged["bars"][0][2] == max(b[2] for b in data["bars"][:3])
    bad = {"start": params["end"], "end": params["start"]}
    assert api_request("GET", "/backtests/bars/AAA", params=bad).status_code == 400


def test_start_validates_before_launching(service):
    def post(**body):
        return api_request("POST", "/backtests/run", json=body)

    assert post(algo="option_regime").status_code == 400
    assert post(algo="orb", overrides=["no equals"]).status_code == 400
    assert post(algo="orb", kind="sweep").status_code == 400
    assert post(algo="orb", hours="9-4").status_code == 422
    # No bars in that range: the command exits at once and leaves nothing behind.
    res = post(algo="orb", start="2020-01-01", end="2020-01-02")
    assert res.status_code == 400 and "no 1-minute bars" in res.json()["detail"]
    assert service.list_runs() == []


def test_start_runs_the_command_and_the_result_is_served(service):
    res = api_request(
        "POST",
        "/backtests/run",
        json={"algo": "orb", "start": str(DAY), "end": str(DAY), "overrides": ["sim.edge=0.2"]},
    )
    assert res.status_code == 200, res.text
    run_id = res.json()["data"]["id"]
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        detail = api_request("GET", f"/backtests/{run_id}").json()["data"]
        if detail["status"] != "running":
            break
        time.sleep(0.3)
    assert detail["status"] == "done", detail["console"]
    assert detail["source"] == "dashboard" and detail["set"] == ["sim.edge=0.2"]
    assert detail["overrides"] == {"sim.edge": 0.2} and detail["from"] == str(DAY)
    assert detail["summary"]["trades"] == len([t for t in detail["trades"] if t["exit_time"]])
    assert api_request("DELETE", f"/backtests/{run_id}").status_code == 200
    assert service.list_runs() == []


def test_one_backtest_at_a_time_and_stop(service):
    import os
    import subprocess
    import sys

    path = os.path.join(service.results_dir, "orb_run_20261114_090000")
    os.makedirs(path)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    try:
        with open(os.path.join(path, "meta.json"), "w") as f:
            json.dump(
                {"algo": "orb", "kind": "run", "pid": proc.pid, "started": "2026-11-14T09:00:00"}, f
            )
        assert service.list_runs()[0]["status"] == "running"
        again = api_request("POST", "/backtests/run", json={"algo": "orb"})
        assert again.status_code == 400 and "already running" in again.json()["detail"]
        assert api_request("DELETE", "/backtests/orb_run_20261114_090000").status_code == 400
        assert api_request("POST", "/backtests/orb_run_20261114_090000/stop").status_code == 200
        proc.wait(timeout=10)
        assert service.list_runs()[0]["status"] == "stopped"
    finally:
        proc.kill()


def _fill(n, algo, symbol, side, shares, price, time, fee=1.0):
    return {
        "execId": f"x{n}", "permId": 9000 + n, "orderId": n, "symbol": symbol, "side": side,
        "shares": shares, "price": price, "time": time, "orderRef": f"algo:{algo}",
        "commission": fee, "secType": "STK",
    }  # fmt: skip


def test_scorecard_reads_the_saved_fills_only(service):
    """GET /backtests/scorecard: per algo, the day's and all closed trades with
    fees, open lots, the expectation and its checks, from data/executions.
    Not shadowed by /{run_id}; an unsaved day is a 404."""
    from backtest.performance import scorecard

    empty = api_request("GET", "/backtests/scorecard").json()["data"]
    assert empty == {"day": None, "days": [], "rows": [], "account": None}
    folder = service.data_dir + "/executions"
    scorecard.save(folder, [
        _fill(1, "orb", "AAA", "BOT", 10, 100.0, "2026-11-23T15:00:00+00:00"),
        _fill(2, "orb", "AAA", "SLD", 10, 101.0, "2026-11-23T16:00:00+00:00"),
        _fill(3, "orb", "BBB", "BOT", 5, 50.0, "2026-11-24T15:00:00+00:00"),
        _fill(4, "orb", "BBB", "SLD", 5, 49.0, "2026-11-24T15:30:00+00:00"),
        _fill(5, "gap_continuation", "CCC", "BOT", 3, 20.0, "2026-11-24T15:00:00+00:00"),
    ])  # fmt: skip
    tws = {"base": "CAD", "daily": -14.0, "daily_usd": -10.0, "closed_usd": -7.0, "rest_usd": -3.0}
    scorecard.save_account(folder, tws, datetime(2026, 11, 24, 16, 37, tzinfo=scorecard.NY))
    data = api_request("GET", "/backtests/scorecard").json()["data"]
    assert data["account"] == {"at": "2026-11-24T16:37:00-05:00", **tws, "later": 0}
    assert data["day"] == "2026-11-24" and data["days"] == ["2026-11-23", "2026-11-24"]
    orb = next(r for r in data["rows"] if r["algo"] == "orb")
    assert (orb["trades"], orb["net"], orb["fees"]) == (1, -7.0, 2.0)
    assert (orb["all_trades"], orb["all_net"], orb["all_fees"]) == (2, 1.0, 4.0)
    assert orb["expectation"]["min_trades"] > 0 and orb["checks"][0]["status"] == "WAIT"
    gap = next(r for r in data["rows"] if r["algo"] == "gap_continuation")
    assert gap["all_trades"] == 0 and gap["open"][0]["symbol"] == "CCC"
    first = api_request("GET", "/backtests/scorecard?day=2026-11-23").json()["data"]
    assert first["upto"] == ["2026-11-23"] and first["account"] is None
    assert next(r for r in first["rows"] if r["algo"] == "orb")["all_trades"] == 1
    missing = api_request("GET", "/backtests/scorecard?day=2026-11-25")
    assert missing.status_code == 404 and "2026-11-23, 2026-11-24" in missing.json()["detail"]


def test_calendar_has_the_scorecards_total_for_every_saved_day(service, monkeypatch):
    """GET /backtests/calendar: a trade counts on the day it closed, a saved day without one is 0."""
    from backtest.performance import scorecard

    from app.services.algos import backtest_service as module

    monkeypatch.setattr(module, "now_ny", lambda: datetime(2026, 12, 26, 12, 0))
    empty = api_request("GET", "/backtests/calendar").json()["data"]
    assert empty == {"days": [], "holidays": []}
    folder = service.data_dir + "/executions"
    scorecard.save(folder, [
        _fill(1, "orb", "AAA", "BOT", 10, 100.0, "2026-11-23T15:00:00+00:00"),
        _fill(2, "orb", "AAA", "SLD", 10, 101.0, "2026-11-24T16:00:00+00:00"),
        _fill(3, "orb", "BBB", "BOT", 5, 50.0, "2026-11-24T15:00:00+00:00"),
        _fill(4, "orb", "BBB", "SLD", 5, 49.0, "2026-11-24T15:30:00+00:00"),
        _fill(5, "gap_continuation", "CCC", "BOT", 3, 20.0, "2026-11-24T15:00:00+00:00"),
        _fill(6, "gap_continuation", "CCC", "SLD", 3, 30.0, "2026-11-24T16:00:00+00:00"),
    ])  # fmt: skip
    tws = {"base": "CAD", "daily": -14.0, "daily_usd": -10.0, "closed_usd": -7.0, "rest_usd": -3.0}
    scorecard.save_account(folder, tws, datetime(2026, 11, 24, 16, 37, tzinfo=scorecard.NY))
    data = api_request("GET", "/backtests/calendar").json()["data"]
    assert data["holidays"] == ["2026-11-26", "2026-12-25"]
    first, second = data["days"]
    assert (first["day"], first["trades"], first["net"], first["algos"]) == ("2026-11-23", 0, 0, [])
    assert first["account"] is None and second["account"]["daily"] == -14.0
    assert (second["trades"], second["net"], second["fees"]) == (3, 29.0, 6.0)
    assert [(r["algo"], r["trades"], r["net"]) for r in second["algos"]] == [
        ("gap_continuation", 1, 28.0),
        ("orb", 2, 1.0),
    ]
    for d in data["days"]:
        rows = api_request("GET", f"/backtests/scorecard?day={d['day']}").json()["data"]["rows"]
        assert d["net"] == round(sum(r["net"] for r in rows), 2)
        assert d["incomplete"] is False
    early = {"2026-11-23": "2026-11-23T16:30:00-05:00", "2026-11-24": "2026-11-24T20:30:00-05:00"}
    scorecard._write(
        folder, scorecard.SAVED, early
    )  # the 23rd saved before its evening session ended
    days = api_request("GET", "/backtests/calendar").json()["data"]["days"]
    assert [d["incomplete"] for d in days] == [True, False]


def test_calendar_shows_today_as_it_stands(service, monkeypatch):
    """Today from the IB session: closed trades per algo, and what each still holds, only as far as
    the account holds it, at the account's price."""
    from backtest.performance import scorecard

    folder = service.data_dir + "/executions"
    scorecard.save(folder, [
        _fill(1, "pairs_stat_arb", "XLK", "BOT", 10, 100.0, "2026-12-28T15:00:00+00:00"),
    ])  # fmt: skip
    live = {
        "day": "2026-12-29",
        "fills": [
            _fill(2, "orb", "AAA", "BOT", 10, 100.0, "2026-12-29T15:00:00+00:00"),
            _fill(3, "orb", "AAA", "SLD", 10, 101.0, "2026-12-29T15:30:00+00:00"),
            _fill(4, "gap_continuation", "CCC", "SLD", 3, 20.0, "2026-12-29T15:00:00+00:00"),
            _fill(5, "orb", "DDD", "BOT", 5, 50.0, "2026-12-29T15:00:00+00:00"),  # no longer held
        ],
        "positions": [
            {"symbol": "XLK", "secType": "STK", "position": 4.0, "marketPrice": 102.0},
            {"symbol": "CCC", "secType": "STK", "position": -3.0, "marketPrice": 18.0},
            {"symbol": "DDD", "secType": "OPT", "position": 5.0, "marketPrice": 9.0},
        ],
        "account": None,
    }
    before, today = service.calendar(live)["days"]
    assert before["day"] == "2026-12-28" and "live" not in before
    assert (today["day"], today["live"], today["trades"], today["net"]) == (
        "2026-12-29",
        True,
        1,
        8.0,
    )
    assert (today["open"], today["open_net"]) == (2, 14.0)  # XLK 4 x +2, CCC 3 x +2
    assert {
        r["algo"]: (r["trades"], r["net"], r["open"], r["open_net"]) for r in today["algos"]
    } == {
        "orb": (1, 8.0, 0, 0.0),
        "gap_continuation": (0, 0, 1, 6.0),
        "pairs_stat_arb": (0, 0, 1, 8.0),
    }
    assert scorecard.saved_days(folder, "9999") == ["2026-12-28"]  # today is saved nowhere


def test_today_is_read_from_the_ib_session(service, monkeypatch):
    import asyncio

    from app.core.errors import NotConnectedError
    from app.services.algos import backtest_service as module

    now = [datetime(2026, 12, 29, 11, 0, tzinfo=module.NY)]
    fills = [_fill(1, "orb", "AAA", "BOT", 1, 1.0, "2026-12-29T15:00:00+00:00")]

    async def answer(value):
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(module, "now_ny", lambda: now[0])
    monkeypatch.setattr(module.order_service, "get_executions", lambda: answer(fills))
    monkeypatch.setattr(module, "settled_portfolio_items", lambda: answer([]))
    monkeypatch.setattr(module.account_service, "get_pnl", lambda: answer(NotConnectedError("x")))
    live = asyncio.run(service.today())
    assert (live["day"], live["fills"], live["account"]) == ("2026-12-29", fills, None)
    # IB's figure can't be read for a minute after a fill: the last one of the day stands
    figures = [{"daily_usd": -6.0}]  # then none
    monkeypatch.setattr(module.account_service, "get_pnl", lambda: answer([]))
    monkeypatch.setattr(module.account_service, "get_account_summary", lambda: answer([]))
    monkeypatch.setattr(
        module.paper_scorecard, "account_today", lambda *a: figures.pop() if figures else None
    )
    first = asyncio.run(service.today())["account"]
    now[0] += timedelta(seconds=30)
    assert asyncio.run(service.today())["account"] == first
    assert first["daily_usd"] == -6.0
    now[0] = datetime(2026, 12, 26, 11, 0, tzinfo=module.NY)  # a Saturday without fills
    assert asyncio.run(service.today()) is None
    monkeypatch.setattr(
        module.order_service, "get_executions", lambda: answer(NotConnectedError("x"))
    )
    assert asyncio.run(service.today()) is None


def test_research_folders_in_results_are_not_runs(service):
    """11-27: after_close, ttr_r456 ... showed as 34 'failed' runs."""
    import os

    write_run(service)
    for name in ("after_close", "ttr_r456"):
        os.makedirs(os.path.join(service.results_dir, name, "2026-11-27"))
    ids = [r["id"] for r in service.list_runs()]
    assert ids == ["orb_run_20261114_101500"]
