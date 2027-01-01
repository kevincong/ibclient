"""The account's day loss limit: counted only when it lasts, kept over a restart, told on paper, and on a
live account nothing new is opened while closes and stops go out. Fake IB: nothing is sent anywhere."""

import ast
import asyncio
import json
from datetime import datetime

import pytest

from app.core import paths
from app.core.errors import DayLossError
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection
from app.core.market_calendar import NY
from app.core.orders import day_loss
from app.services.market.option_service import option_service
from app.services.orders import day_loss_watch
from conftest import api_request
from tests.market.test_options import opt_ib  # noqa: F401 (fixture)
from tests.orders.test_close_safety import AAPL, broker  # noqa: F401 (fixture)
from tests.orders.test_paper_only import STOCK_ROUTES
from tests.orders.test_services import _pos

MON = datetime(2026, 12, 28, 11, 0, tzinfo=NY)


@pytest.fixture
def clock(monkeypatch):
    """New York time ``c.now`` and a monotonic ``c.t``; a fresh watch."""

    class C:
        now, t = MON, 1000.0

    monkeypatch.setattr(day_loss, "now_ny", lambda: C.now)
    monkeypatch.setattr(day_loss.clock, "monotonic", lambda: C.t)
    monkeypatch.setattr(day_loss, "LIMIT_PCT", 1.0)
    fresh(monkeypatch)
    return C


def fresh(monkeypatch):
    """A restart."""
    monkeypatch.setattr(day_loss, "_watch", day_loss.Watch())


def see(daily, value=None, account="U1"):
    """One reading; the account began the day with 100,000 CAD."""
    value = 100_000 + (daily or 0) if value is None else value
    day_loss._watch.update(
        [{"account": account, "dailyPnL": daily}],
        [{"tag": "NetLiquidation", "account": account, "value": value, "currency": "CAD"}],
    )


def lose(clock, daily=-1000.0):
    see(daily)
    clock.t += day_loss.HOLD_S
    see(daily)


# ---- when it counts


def test_it_is_a_share_of_what_the_day_began_with(clock):
    lose(clock, -999.9)
    assert day_loss.hit_today() is None
    lose(clock, -1000.0)
    hit = day_loss.hit_today()
    assert (hit["daily"], hit["limit"], hit["currency"]) == (-1000.0, 1000.0, "CAD")
    assert "U1" not in day_loss.PATH.read_text()  # never an account number


def test_a_dip_at_a_fill_doesnt_count(clock):
    see(-2017.0)
    clock.t += day_loss.HOLD_S - 1
    see(-2017.0)
    assert day_loss.hit_today() is None
    see(-600.0)
    clock.t += 5
    see(-1100.0)  # the minute starts again
    clock.t += 30
    see(-1100.0)
    assert day_loss.hit_today() is None


@pytest.mark.parametrize("bad", [(None, None), (-5000.0, 0.0)])
def test_an_unread_account_is_neither_over_nor_under(clock, bad):
    see(-1000.0)
    clock.t += 30
    see(*bad)
    assert day_loss.hit_today() is None
    clock.t += 30
    see(-1000.0)
    assert day_loss.hit_today()


def test_one_of_two_accounts_is_enough(clock):
    rows = [{"account": "U1", "dailyPnL": 50.0}, {"account": "U2", "dailyPnL": -200.0}]
    worth = [
        {"tag": "NetLiquidation", "account": a, "value": v, "currency": "USD"}
        for a, v in (("U1", 500_000.0), ("U2", 9_800.0))
    ]
    for _ in range(2):
        day_loss._watch.update(rows, worth)
        clock.t += day_loss.HOLD_S
    assert day_loss.hit_today()["limit"] == pytest.approx(100.0)


def test_it_stays_after_a_recovery_and_a_restart_until_the_next_trading_day(clock, monkeypatch):
    lose(clock)
    at = day_loss.hit_today()["at"]
    see(-100.0)
    fresh(monkeypatch)
    lose(clock, -1500.0)
    assert day_loss.hit_today()["at"] == at  # the first time counts
    clock.now = datetime(2026, 12, 28, 20, 29, tzinfo=NY)
    assert day_loss.hit_today()
    clock.now = datetime(2026, 12, 28, 20, 30, tzinfo=NY)  # IB's figure is Tuesday's by now
    assert day_loss.hit_today() is None


@pytest.mark.parametrize(
    ("at", "day"),
    [
        ("2026-12-24 20:29", "2026-12-24"),
        ("2026-12-24 20:30", "2026-12-28"),  # Christmas, then a weekend
        ("2026-12-27 12:00", "2026-12-28"),
    ],
)
def test_the_trading_day(at, day):
    assert str(day_loss.trading_day(datetime.fromisoformat(at).replace(tzinfo=NY))) == day


def test_yesterdays_figure_read_after_the_turn_isnt_todays_loss(clock):
    lose(clock)
    clock.now = datetime(2026, 12, 28, 20, 31, tzinfo=NY)
    lose(clock)  # IB hasn't turned yet
    clock.t += day_loss.HOLD_S
    see(-1000.0)
    assert day_loss.hit_today() is None
    see(-3.0)
    lose(clock, -1200.0)  # a real one
    assert day_loss.hit_today()["day"] == "2026-12-29"


def test_a_file_that_cant_be_written_or_read_still_counts(clock, monkeypatch, tmp_path):
    monkeypatch.setattr(day_loss, "PATH", tmp_path)  # a folder
    lose(clock)
    assert day_loss.hit_today()


def test_the_default_is_three_percent():
    import os

    if "IB_DAY_LOSS_PCT" not in os.environ:
        assert day_loss.LIMIT_PCT == 3.0


def test_off(clock, monkeypatch):
    lose(clock)
    monkeypatch.setattr(day_loss, "LIMIT_PCT", 0.0)
    assert day_loss.hit_today() is None and day_loss.status("live_trading") is None
    asyncio.run(day_loss_watch.run())  # ends at once


# ---- what it does

CLOSES = {"/orders/stop", "/orders/trailing-stop", "/positions/close/AAPL", "/positions/close-all"}


@pytest.fixture
def account(broker, clock):  # noqa: F811
    """``account(held, accounts)``: AAPL held, past the limit."""

    def install(held, accounts=("U1234567",)):
        ib = broker([_pos(AAPL, held)] if held else [])
        ib.client.getReqId = iter(range(1, 99)).__next__
        ib.managedAccounts = lambda: list(accounts)
        lose(clock)
        return ib

    return install


def send(path, **over):
    body = STOCK_ROUTES[path]
    return api_request("POST", path, **({"json": body | over} if body else {}))


@pytest.mark.parametrize("path", sorted(set(STOCK_ROUTES) - CLOSES))
def test_a_live_account_opens_nothing_new(account, path):
    ib = account(0)
    r = send(path, action="BUY")
    assert (
        r.status_code == 403 and "past its limit of 1,000 (1% of its value)" in r.json()["detail"]
    )
    assert ib.placed == []


@pytest.mark.parametrize("path", sorted(CLOSES))
def test_closes_and_stops_go_out(account, path):
    ib = account(10)
    assert send(path).status_code == 200 and ib.placed


@pytest.mark.parametrize("path", ["/orders/market", "/orders/limit", "/orders/on-close"])
def test_an_order_may_reduce_what_is_held_and_no_more(account, path):
    ib = account(10)
    extra = {"limit_price": 100} if path == "/orders/limit" else {}
    assert send(path, action="SELL", quantity=10, **extra).status_code == 200
    assert send(path, action="SELL", quantity=11, **extra).status_code == 403
    assert send(path, action="BUY", quantity=1, **extra).status_code == 403
    assert len(ib.placed) == 1


def test_a_short_may_be_bought_back(account):
    ib = account(-10)
    assert send("/orders/market", action="BUY", quantity=10).status_code == 200
    assert send("/orders/market", action="SELL", quantity=1).status_code == 403
    assert len(ib.placed) == 1


def test_a_quick_order_that_would_turn_the_position_round_is_refused(account):
    ib = account(10)
    assert send("/orders/quick", action="SELL").status_code == 403 and ib.placed == []


@pytest.mark.parametrize("path", sorted(STOCK_ROUTES))
def test_paper_is_only_told(account, path):
    ib = account(10, ["DU1"])
    assert send(path).status_code == 200 and ib.placed


def test_a_paper_account_blocks_too_when_asked_to(account, monkeypatch):
    ib = account(10, ["DU1"])
    monkeypatch.setattr(day_loss, "ON_PAPER", True)
    assert send("/orders/market", action="BUY").status_code == 403 and ib.placed == []
    assert send("/positions/close/AAPL").status_code == 200 and ib.placed
    assert day_loss.status("paper_trading")["blocks"] is True


def test_before_the_limit_a_live_account_trades(broker, clock):  # noqa: F811
    ib = broker([])
    ib.managedAccounts = lambda: ["U1234567"]
    see(-1000.0)
    assert send("/orders/market").status_code == 200 and ib.placed


def test_options_only_what_reduces_them(opt_ib, clock):  # noqa: F811
    opt_ib.managedAccounts = lambda: ["U1234567"]
    expiry = opt_ib.chain["expirations"][1]
    call = asyncio.run(contracts.options("XYZ", [(expiry, 100.0, "C")]))[0]
    opt_ib.held = [(call, 2)]
    lose(clock)
    leg = {"expiry": expiry, "strike": 100.0, "right": "C", "action": "SELL", "ratio": 1}
    asyncio.run(option_service.place_legs_order("XYZ", [leg], quantity=2))
    assert len(opt_ib.placed) == 1
    for legs, n in (([leg], 3), ([leg | {"action": "BUY"}], 1)):
        with pytest.raises(DayLossError):
            asyncio.run(
                option_service.place_legs_order("XYZ", legs, quantity=n, allow_undefined_risk=True)
            )
    assert len(opt_ib.placed) == 1


def test_every_function_that_sends_an_order_asks_or_only_ends_a_position():
    ends = {
        "order_service.place_stop_order",
        "order_service.place_trailing_stop_order",
        "position_service._close",
        "position_service._close_one",
        "option_service._close_option",
        "bracket_exits._resize",
        "arrivals.place",
    }
    asks, silent = set(), set()
    for file in (paths.BACKEND / "app").rglob("*.py"):
        for fn in ast.walk(ast.parse(file.read_text())):
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                calls = {ast.unparse(c.func) for c in ast.walk(fn) if isinstance(c, ast.Call)}
                if any(c.endswith(".placeOrder") or c == "arrivals.place" for c in calls):
                    (asks if "day_loss.refuse_new" in calls else silent).add(
                        f"{file.stem}.{fn.name}"
                    )
    assert len(asks) == 6 and silent <= ends, silent - ends


# ---- who hears of it


def test_health_and_discord(clock, monkeypatch):
    from tools.discord_notifier import health_alerts

    see(-400.0)
    monkeypatch.setattr(ib_connection, "mode", "live_trading")
    got = api_request("GET", "/health").json()["day_loss"]
    assert got == {"limit_pct": 1.0, "daily": -400.0, "limit": 1000.0, "currency": "CAD", "hit_at": None, "blocks": False}  # fmt: skip
    up = {"ib_connected": True, "ib_server_connected": True, "market_data": {"live": True}}
    assert "day_loss" not in health_alerts(up | {"day_loss": got}, MON)
    lose(clock)
    for mode, blocks, says in (("live_trading", True, "nothing new"), ("paper_trading", False, "warning only")):  # fmt: skip
        monkeypatch.setattr(ib_connection, "mode", mode)
        got = api_request("GET", "/health").json()["day_loss"]
        assert got["blocks"] is blocks and got["hit_at"].startswith("2026-12-28T11:00")
        assert says in health_alerts(up | {"day_loss": got}, MON)["day_loss"]


def test_the_watch_reads_the_account_and_outlives_a_failed_read(clock, monkeypatch):
    reads = []

    async def pnl():
        reads.append(1)
        if len(reads) == 1:
            raise TimeoutError
        clock.t += day_loss.HOLD_S
        return [{"account": "U1", "dailyPnL": -1000.0}]

    async def summary():
        return [{"tag": "NetLiquidation", "account": "U1", "value": 99_000.0, "currency": "USD"}]

    monkeypatch.setattr(type(ib_connection), "connected", property(lambda _: True))
    monkeypatch.setattr(day_loss_watch.account_service, "get_pnl", pnl)
    monkeypatch.setattr(day_loss_watch.account_service, "get_account_summary", summary)
    monkeypatch.setattr(day_loss_watch, "EVERY_S", 0)

    async def go():
        task = asyncio.create_task(day_loss_watch.run())
        while not day_loss.hit_today():
            await asyncio.sleep(0)
        task.cancel()

    asyncio.run(asyncio.wait_for(go(), 5))
    assert json.loads(day_loss.PATH.read_text())["day"] == "2026-12-28"


# ---- the watch


def test_the_backend_watches_from_its_start_to_its_stop(monkeypatch):
    """Without this task there is no limit at all."""
    import main

    seen = []

    async def nothing(*args):
        return None

    async def check():
        seen.append("read")

    monkeypatch.setattr(ib_connection, "start", nothing)
    monkeypatch.setattr(ib_connection, "disconnect", nothing)
    monkeypatch.setattr(main.conn_events, "enable", lambda *a: None)
    monkeypatch.setattr(day_loss_watch, "check", check)
    monkeypatch.setattr(day_loss_watch, "EVERY_S", 0.01)

    async def run():
        async with main.lifespan(main.app):
            await asyncio.sleep(0.05)
        reads = len(seen)
        await asyncio.sleep(0.03)
        assert reads >= 2 and len(seen) == reads  # it ended with the backend

    asyncio.run(run())


def test_an_account_that_cant_be_read_doesnt_end_the_watch_and_is_logged_once(monkeypatch, caplog):
    answers = iter(["down", "down", "fine", "down"])
    done = []

    async def check():
        done.append(next(answers, "fine"))
        if done[-1] == "down":
            raise RuntimeError("no answer")

    monkeypatch.setattr(day_loss_watch, "check", check)
    monkeypatch.setattr(day_loss_watch, "EVERY_S", 0)

    async def run():
        task = asyncio.create_task(day_loss_watch.run())
        while len(done) < 6:
            await asyncio.sleep(0)
        task.cancel()

    asyncio.run(run())
    assert len([r for r in caplog.records if "can't be read" in r.message]) == 2  # each outage once


def test_nothing_is_asked_while_tws_is_away(monkeypatch):
    monkeypatch.setattr(type(ib_connection), "connected", property(lambda self: False))

    async def never(*args):
        raise AssertionError("asked")

    monkeypatch.setattr(day_loss_watch.account_service, "get_pnl", never)
    asyncio.run(day_loss_watch.check())
