"""The allocator: what each algo's usual size is multiplied by, from the market's state (on) and the algos'
risk (off until switched on), and that every algo that asks uses it for purchases only."""

import asyncio
import json
from datetime import date, datetime, timedelta

import pytest
import rsi_pullback_algo as rsi
from backtest.performance import scorecard
from pydantic import ValidationError

import tests.strategies.test_low_close_rebound as low
from app.core import allocator as rules
from app.core.errors import MarketDataError
from app.core.market_calendar import NY, is_trading_day, sessions_before
from app.services.algos import allocator_service as module
from app.services.algos.allocator_service import allocator_service as service
from conftest import api_request
from tests.algo_shared.test_daily_algos_edges import DECIDE, DIP, UP, daily, do, hold, quote, sent
from tests.strategies.test_low_close_rebound import algo  # noqa: F401  (its algo with five stocks and a signal)
from utils import BackendClient
from utils import client as client_module

TODAY = date(2026, 12, 23)
DAYS = sessions_before(TODAY, 3)
OFF = rules.Settings()
STATE = rules.Settings(by_state=True)
BOTH = rules.Settings(by_state=True, by_risk=True)
RISK = rules.Settings(by_risk=True)


# ---- the rules


@pytest.mark.parametrize(
    ("vix", "ratio", "state"),
    [
        (14.99, 0.89, "CALM"),
        (15.0, 0.89, "NORMAL"),
        (14.99, 0.901, "NORMAL"),
        (24.99, 0.99, "NORMAL"),
        (25.0, 0.99, "STRESSED"),
        (14.0, 1.001, "STRESSED"),
        (25.0, 1.001, "CRISIS"),
        (35.0, 0.8, "CRISIS"),
        (12.0, None, "NORMAL"),
        (25.0, None, "STRESSED"),
        (35.0, None, "CRISIS"),
    ],
)
def test_the_states(vix, ratio, state):
    far = dict.fromkeys(DAYS, vix / ratio) if ratio else {}
    assert rules.classify(dict.fromkeys(DAYS, vix), far, DAYS) == state


def test_the_ratio_is_the_mean_of_three_sessions_and_vix_the_last_close():
    vix = dict(zip(DAYS, (40.0, 20.0, 20.0), strict=True))
    far = dict(zip(DAYS, (32.0, 22.0, 22.0), strict=True))  # 1.25, 0.91, 0.91: mean 1.02
    assert rules.classify(vix, far, DAYS) == "STRESSED"
    assert rules.classify({d: vix[d] for d in DAYS[1:]}, far, DAYS) == "NORMAL"  # a hole: VIX alone
    assert rules.classify({d: vix[d] for d in DAYS[:2]}, far, DAYS) is None


def test_the_sessions_before_skip_weekends_and_holidays():
    assert sessions_before(date(2026, 12, 28), 3) == ["2026-12-22", "2026-12-23", "2026-12-24"]


def swings(sd, n=126):
    return [sd, -sd] * (n // 2)


def test_risk_weights_are_one_over_the_swing_kept_in_bounds_with_a_mean_of_one():
    got = rules.risk_weights({"a": swings(10), "b": swings(12.5)})
    assert got == {"a": pytest.approx(10 / 9), "b": pytest.approx(8 / 9)}
    wide = rules.risk_weights({"a": swings(1), "b": swings(100), "c": swings(100)})
    assert wide == {"a": pytest.approx(1.8), "b": pytest.approx(0.6), "c": pytest.approx(0.6)}
    assert sum(wide.values()) == pytest.approx(3)


def test_risk_weights_look_at_the_last_sessions_and_need_all_of_them():
    old = {"a": swings(500, 50) + swings(10), "b": swings(12.5)}
    assert rules.risk_weights(old)["a"] == pytest.approx(10 / 9)
    assert rules.risk_weights({"a": swings(10), "b": swings(10, 124)}) == {}  # one alone
    assert rules.risk_weights({"a": swings(10), "b": [0.0] * 126}) == {}


@pytest.mark.parametrize(
    ("key", "settings", "state", "weights", "size"),
    [
        ("rsi_pullback", STATE, "CALM", {}, 0.5),
        ("rsi_pullback", STATE, "CRISIS", {}, 1.5),
        ("rsi_pullback", STATE, None, {}, 1.0),
        ("rsi_pullback", OFF, "CRISIS", {}, 1.0),
        ("orb", STATE, "CRISIS", {}, 1.0),  # not an algo it helps
        ("orb", STATE, "NORMAL", {"orb": 0.7}, 1.0),  # risk is off
        ("orb", RISK, "NORMAL", {"orb": 0.7}, 0.7),
        ("orb", RISK, "NORMAL", {}, 1.0),
        ("rsi_pullback", BOTH, "CALM", {"rsi_pullback": 1.2}, 0.6),
        ("rsi_pullback", BOTH, "CRISIS", {"rsi_pullback": 1.2}, 1.5),  # 1.8, kept at the ceiling
        ("rsi_pullback", BOTH, "CALM", {"rsi_pullback": 0.6}, 0.5),
        (
            "orb",
            rules.Settings(by_risk=True, algos={"orb": {"by_risk": True, "least": 0, "most": 0}}),
            None,
            {"orb": 1.2},
            0.0,
        ),
        (
            "orb",
            rules.Settings(by_risk=True, ceiling=0.25),
            None,
            {"orb": 1.2},
            0.25,
        ),  # above every bound
        ("orb", rules.Settings(ceiling=0.25), "CRISIS", {"orb": 1.2}, 1.0),  # off is off
        (
            "rsi_pullback",
            rules.Settings(by_state=True, ceiling=0.6),
            None,
            {},
            0.6,
        ),  # no VIX: the cap holds
        (
            "orb",
            rules.Settings(by_state=True, algos={"orb": {"least": 0, "most": 0}}),
            "CALM",
            {},
            0.0,
        ),
        ("orb", rules.Settings(algos={"orb": {"least": 1.2, "most": 1.5}}), "CRISIS", {}, 1.0),
        (
            "orb",
            rules.Settings(
                by_risk=True, algos={"orb": {"by_risk": True, "least": 1.2, "most": 1.5}}
            ),
            None,
            {},
            1.0,
        ),  # too few sessions
    ],
)
def test_the_size(key, settings, state, weights, size):
    assert rules.size(key, settings, state, weights) == size


@pytest.mark.parametrize(
    "bad",
    [
        {"ceiling": 2.5},
        {"algos": {"orb": {"least": 1.2, "most": 1.0}}},
        {"algos": {"orb": {"by_vix": True}}},
        {"state_sizes": {"CALM": 1}},
        {"state_sizes": dict.fromkeys(rules.STATES, 3)},
        {"by_riks": True},
    ],
)
def test_settings_that_make_no_sense_are_refused(bad):
    with pytest.raises(ValidationError):
        rules.Settings(**bad)
    before = api_request("GET", "/allocator/").json()["data"]["settings"]
    assert api_request("POST", "/allocator/settings", json=bad).status_code == 422
    assert api_request("GET", "/allocator/").json()["data"]["settings"] == before


def test_nothing_is_on_until_somebody_switches_it_on():
    assert (OFF.by_state, OFF.by_risk) == (False, False)
    for key in module.TITLES:
        for state in rules.STATES:
            assert rules.size(key, OFF, state, dict.fromkeys(module.TITLES, 0.6)) == 1.0


# ---- the service


@pytest.fixture(autouse=True)
def market(monkeypatch):
    """VIX 14 (calm) on the three sessions before Wednesday 12-23, 10:00."""

    class M:
        now = datetime(2026, 12, 23, 10, 0, tzinfo=NY)
        bars = {"VIX": 14.0, "VIX3M": 16.0}  # noqa: RUF012
        asked: list = []  # noqa: RUF012

    M.asked = []

    async def history(symbol, bar_size, duration, use_rth, index):
        M.asked.append((symbol, bar_size, use_rth, index))
        if M.bars.get(symbol) is None:
            raise MarketDataError("no bars")
        rows = [{"date": d, "close": M.bars[symbol]} for d in sessions_before(M.now.date(), 5)]
        return [*rows, {"date": str(M.now.date()), "close": 90.0}]  # today's, still moving

    monkeypatch.setattr(module, "now_ny", lambda: M.now)
    monkeypatch.setattr(module.market_service, "get_history", history)
    return M


@pytest.fixture
def by_state():
    service.save(STATE, "test")


def ask(key):
    return api_request("GET", f"/allocator/size/{key}").json()["data"]


def test_an_algo_gets_its_size_and_why_and_it_is_recorded(market, by_state):
    assert ask("rsi_pullback") == {"size": 0.5, "why": "market CALM"}
    assert ask("orb") == {"size": 1.0, "why": "the usual size"}  # stress doesn't help it
    kept = json.loads((service.folder / "2026-12-23.json").read_text())
    assert kept["sizes"] == {"rsi_pullback": 0.5, "orb": 1.0} and kept["market"]["vix"] == 14.0
    assert kept["would"] == kept["sizes"]  # no risk weights yet: both parts on gives the same
    assert market.asked == [("VIX", "1 day", True, "CBOE"), ("VIX3M", "1 day", True, "CBOE")]
    assert api_request("GET", "/allocator/size/book_recorder").status_code == 404


@pytest.mark.parametrize("gone", ["VIX", "VIX3M"])
def test_a_size_given_without_all_figures_is_worked_out_anew_when_asked_again(
    market, by_state, gone
):
    """The algo itself asks once a day; this is a restart of it."""
    figure, market.bars[gone] = market.bars[gone], None
    first = ask("rsi_pullback")
    assert first["size"] == 1.0 and first["why"].startswith("market")
    row = rows_by_key()["rsi_pullback"]
    assert (row["size"], row["given"]) == (1.0, True)  # what the running algo trades by
    market.bars[gone] = figure
    assert ask("rsi_pullback") == {"size": 0.5, "why": "market CALM"}
    assert ask("rsi_pullback")["why"] == "as given earlier today"


def test_the_card_shows_the_size_an_algo_was_given_not_the_one_it_would_get(market, by_state):
    assert rows_by_key()["rsi_pullback"]["given"] is False
    ask("rsi_pullback")
    service.save(OFF, "test")
    rows = rows_by_key()
    assert (rows["rsi_pullback"]["size"], rows["rsi_pullback"]["given"]) == (0.5, True)
    assert (rows["low_close_rebound"]["size"], rows["low_close_rebound"]["given"]) == (1.0, False)


def test_a_day_keeps_its_first_size_when_the_algo_restarts_and_the_settings_change(
    market, by_state
):
    assert ask("rsi_pullback")["size"] == 0.5
    service.save(OFF, "test")
    assert ask("rsi_pullback") == {"size": 0.5, "why": "as given earlier today"}
    market.now = datetime(2026, 12, 24, 10, 0, tzinfo=NY)
    assert ask("rsi_pullback") == {"size": 1.0, "why": "the usual size"}


def test_a_new_day_reads_the_market_again(market, by_state):
    assert ask("rsi_pullback")["size"] == 0.5
    market.now, market.bars = datetime(2026, 12, 24, 10, 0, tzinfo=NY), {"VIX": 26.0, "VIX3M": 24.0}
    assert ask("rsi_pullback") == {"size": 1.5, "why": "market CRISIS"}


def test_settings_are_kept_and_a_broken_file_means_the_defaults(market):
    saved = rules.Settings(ceiling=1.2, algos={"orb": {"least": 0.8, "most": 1.1}})
    r = api_request("POST", "/allocator/settings", json=saved.model_dump())
    assert r.status_code == 200 and r.json()["data"]["settings"]["ceiling"] == 1.2
    assert service.settings() == saved and ask("rsi_pullback") == {
        "size": 1.0,
        "why": "the usual size",
    }
    (service.folder / "settings.json").write_text("{")
    assert service.settings() == rules.Settings()


def test_every_change_is_kept_with_who_when_and_why(market):
    assert api_request("GET", "/allocator/").json()["data"]["last_change"] is None
    tag = {"X-Order-Ref": "manual:dashboard"}
    for _ in range(2):  # the same again changes nothing
        api_request("POST", "/allocator/settings", headers=tag, json={"ceiling": 1.2})
    service.save(rules.Settings(ceiling=1.2, by_risk=True), "tuner", "steadier in 2027")
    rows = [json.loads(x) for x in (service.folder / "changes.jsonl").read_text().splitlines()]
    at = "2026-12-23T10:00:00-05:00"
    assert rows == [
        {"at": at, "by": "manual:dashboard", "why": "", "changed": {"ceiling": [1.5, 1.2]}},
        {"at": at, "by": "tuner", "why": "steadier in 2027", "changed": {"by_risk": [False, True]}},
    ]
    assert api_request("GET", "/allocator/").json()["data"]["last_change"] == rows[-1]


def trade(n, key, day, pnl):
    """A round trip of ten shares on ``day`` that made ``pnl`` dollars after its fees."""
    row = {
        "symbol": f"S{n}",
        "shares": 10,
        "secType": "STK",
        "orderRef": f"algo:{key}",
        "commission": 1.0,
    }
    return [
        row | {"execId": f"{n}a", "permId": 2 * n, "orderId": 2 * n, "side": "BOT", "price": 100.0, "time": f"{day}T15:00:00+00:00"},
        row | {"execId": f"{n}b", "permId": 2 * n + 1, "orderId": 2 * n + 1, "side": "SLD", "price": 100 + (pnl + 2) / 10, "time": f"{day}T16:00:00+00:00"},
    ]  # fmt: skip


def paper_days(n, end=date(2026, 12, 23)):
    """``n`` saved sessions up to ``end``: orb swings by 10 dollars, gap by 30."""
    days = [str(end - timedelta(days=i)) for i in range(400) if is_trading_day(end - timedelta(days=i))][:n]  # fmt: skip
    rows = []
    for i, d in enumerate(sorted(days)):
        sign = 1 if i % 2 else -1
        rows += trade(2 * i, "orb", d, 10 * sign) + trade(
            2 * i + 1, "gap_continuation", d, 30 * sign
        )
    scorecard.save(service.executions, rows)


def rows_by_key():
    return {r["key"]: r for r in api_request("GET", "/allocator/").json()["data"]["algos"]}


def test_risk_sizes_come_from_the_months_before_and_wait_for_enough_sessions(market):
    paper_days(60)  # 43 of them before December
    r = rows_by_key()["orb"]
    assert (r["sessions"], r["risk_ready"], r["risk_size"], r["size"], r["with_both"]) == (43, False, 1.5, 1.0, 1.5)  # fmt: skip
    service.save(RISK, "test")
    assert ask("orb") == {"size": 1.0, "why": "risk: too few sessions"}  # shown, not used


def test_risk_sizes_apply_once_switched_on_with_enough_sessions(market):
    paper_days(150)
    before = rows_by_key()
    assert before["orb"]["risk_ready"] and before["orb"]["size"] == 1.0  # off
    service.save(RISK, "test")
    assert ask("orb") == {"size": 1.5, "why": "risk x 1.50"}
    assert ask("gap_continuation") == {"size": 0.5, "why": "risk x 0.50"}


def test_a_trade_counts_at_the_usual_size_by_the_day_it_was_opened(market):
    """Bought at half the size on Monday, sold on Tuesday when the size was 1.5."""
    buy, sell = trade(1, "rsi_pullback", "2026-11-23", 40)
    sell["time"] = "2026-11-24T16:00:00+00:00"
    scorecard.save(service.executions, [buy, sell, *trade(2, "rsi_pullback", "2026-11-24", 30)])
    service.folder.mkdir(exist_ok=True)
    for day, size in (("2026-11-23", 0.5), ("2026-11-24", 1.5)):
        text = json.dumps({"sizes": {"rsi_pullback": size}})
        (service.folder / f"{day}.json").write_text(text)
    assert service.results()["rsi_pullback"] == [pytest.approx(40 / 0.5 + 30 / 1.5)]


def test_a_day_without_a_trade_is_zero_from_the_algos_first_one_on(market):
    scorecard.save(service.executions, trade(1, "gap_continuation", "2026-11-23", 5) + trade(2, "orb", "2026-11-24", 5) + trade(3, "gap_continuation", "2026-11-25", 5))  # fmt: skip
    got = service.results()
    assert got["orb"] == [5.0, 0.0] and got["gap_continuation"] == [5.0, 0.0, 5.0]
    assert got["pairs_stat_arb"] == []


def test_the_overview_without_any_result(market):
    data = api_request("GET", "/allocator/").json()["data"]
    assert data["day"] == "2026-12-23" and data["market"]["state"] == "CALM"
    assert data["settings"]["algos"]["orb"] == {
        "by_state": False,
        "by_risk": True,
        "least": 0.5,
        "most": 1.5,
    }
    rows = {r["key"]: r for r in data["algos"]}
    assert set(rows) == set(module.TITLES) and rows["rsi_pullback"]["size"] == 1.0
    assert (
        rows["rsi_pullback"]["state_size"] == rows["rsi_pullback"]["with_both"] == 0.5
    )  # shown, not used
    assert rows["orb"]["state_size"] is None and rows["orb"]["risk_size"] is None


def test_on_a_weekend_it_is_about_the_next_session(market):
    market.now = datetime(2026, 12, 26, 12, 0, tzinfo=NY)
    assert api_request("GET", "/allocator/").json()["data"]["day"] == "2026-12-28"


# ---- the algos


def test_an_algo_asks_once_a_day_and_has_one_size_all_day(broker, monkeypatch):
    said, now = [], [datetime(2026, 12, 23, 10, 0, tzinfo=NY)]
    monkeypatch.setattr(client_module, "now_ny", lambda: now[0])

    async def go():
        client, out = BackendClient(log=said.append, owner="orb"), []
        client.http = broker.client()
        for answer in (0.5, 1.5):  # the second comes too late for today
            broker.sizes["orb"] = answer
            out.append(await client.size_today())
        now[0] += timedelta(days=1)
        out.append(await client.size_today())
        now[0] += timedelta(days=1)
        broker.sizes.clear()  # not answered: the usual size, also once it would answer again
        out.append(await client.size_today())
        broker.sizes["orb"] = 0.5
        out.append(await client.size_today())
        await client.aclose()
        nobody = BackendClient(log=said.append)
        out.append(await nobody.size_today())  # a tool without a key
        await nobody.aclose()
        return out

    assert asyncio.run(go()) == [0.5, 0.5, 1.5, 1.0, 1.0, 1.0]
    assert said == [f"allocator: size x {x} today (test)" for x in (0.5, 1.5)]


@pytest.mark.parametrize(("size", "shares"), [(None, 19), (0.5, 9), (1.5, 29)])
def test_rsi_buys_by_its_size_and_sells_all_it_holds(broker, monkeypatch, size, shares):
    monkeypatch.setattr(rsi, "now_ny", lambda: DECIDE)
    monkeypatch.setattr(rsi, "SYMBOLS", ["AA", "OLD"])
    if size:
        broker.sizes["rsi_pullback"] = size
    broker.history["AA"] = daily([*UP, UP[-1] - 1, UP[-1] - 9])
    broker.history["OLD"] = daily([*DIP, UP[-1] + 3])
    for symbol in rsi.SYMBOLS:
        quote(broker, symbol)
    a = rsi.RsiPullbackAlgo()
    hold(broker, a, "OLD", 20)
    a.held = {"OLD": 3}
    do(broker, a, a._cycle)
    assert sent(broker) == [("OLD", "SELL", 20), ("AA", "BUY", shares)]  # $2,000 at 100.06


def test_low_close_rebound_buys_by_its_size(broker, algo):  # noqa: F811
    broker.sizes["low_close_rebound"] = 1.5
    low.cycles(algo, 2)
    assert low.sent(broker) == [("BUY", "BBB", 29), ("BUY", "DDD", 29)]


def test_every_trading_algo_asks_for_its_size():
    """A new algo that forgets to is found here. The agents ask in ``agents/account.py``."""
    from pathlib import Path

    from app.services.algos.algo_service import ALGOS

    folder = Path(rsi.__file__).parent
    asks = "self.backend.size_today()"
    scripts = {a["key"]: folder / a["script"] for a in ALGOS if a["key"] in module.TITLES}
    agents = {k for k in scripts if k.startswith("agent_")}
    assert asks in (folder.parent / "agents" / "account.py").read_text() and len(agents) == 2
    shadows = {"futures_trend"}  # places no orders, so it has no size to ask for
    public = {
        k: f for k, f in scripts.items() if "private" not in f.parts and k not in agents | shadows
    }
    assert [k for k, f in public.items() if asks not in f.read_text()] == [] and len(public) == 13


def test_somebody_has_decided_about_every_algo():
    """Yes, or the reason why not, for each part: a new algo needs its line in ``DECIDED``."""
    from app.services.algos.algo_service import ALGOS

    public = {a["key"] for a in ALGOS if a.get("trades", True) and "private" not in a["script"]}
    assert set(rules.DECIDED) == public
    for said in rules.DECIDED.values():
        assert set(said) == {"by_state", "by_risk"} and all(v is None or len(v) > 10 for v in said.values())  # fmt: skip
    assert {k for k, v in rules.DECIDED.items() if v["by_state"] is None} == {"rsi_pullback", "low_close_rebound"}  # fmt: skip
    assert OFF.of("a_new_one") == rules.Sizing() and rules.reasons("a_new_one")["by_state"]


def test_which_parts_an_algo_follows_and_why_not():
    assert OFF.of("rsi_pullback") == rules.Sizing(by_state=True, by_risk=True)
    assert OFF.of("top_trade_rate") == rules.Sizing(by_state=False, by_risk=True)
    assert rules.reasons("top_trade_rate")["by_state"].startswith("not tested")
    assert rules.reasons("month_end_treasury")["by_risk"].startswith("one trade a month")
    rows = rows_by_key()
    assert rows["orb"]["why_not"]["by_state"].startswith("tested")


def test_the_owner_decides_otherwise_for_one_algo(market):
    own = {"orb": {"by_state": True, "by_risk": False}}
    r = api_request("POST", "/allocator/settings", json={"by_state": True, "algos": own})
    assert r.status_code == 200 and ask("orb") == {"size": 0.5, "why": "market CALM"}
    r = api_request("POST", "/allocator/settings", json={"algos": {"nope": {}}})
    assert r.status_code == 400 and "nope" in r.json()["detail"]


def test_risk_is_weighed_among_the_algos_that_follow_it(market):
    paper_days(150)
    service.save(RISK.model_copy(update={"algos": {"gap_continuation": rules.Sizing()}}), "test")
    assert ask("gap_continuation") == {"size": 1.0, "why": "the usual size"}
    assert ask("orb") == {"size": 1.0, "why": "risk: too few sessions"}  # alone: nothing to compare


def test_a_day_that_cant_be_saved_still_gives_the_algo_its_size(
    market, by_state, monkeypatch, caplog
):
    def full(*args):
        raise OSError("disk full")

    monkeypatch.setattr("app.services.algos.allocator_service._write", full)
    assert ask("rsi_pullback") == {"size": 0.5, "why": "market CALM"}
    assert "sizes can't be saved" in caplog.text
