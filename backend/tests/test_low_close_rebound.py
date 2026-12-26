"""Low-close rebound: after a session SPY ended in the low quarter of its range with VIX at 20 or more, the
stocks with the highest 60-session beta are bought at 10:00 and sold from the next session's open."""

import asyncio
import random
from datetime import date, datetime, time, timedelta

import low_close_rebound_algo as lcr
import pytest
from backtest import fetch, runner
from backtest.data import DataStore

from app.core.market_calendar import NY

TUE = datetime(2026, 12, 8, 10, 0, 20, tzinfo=NY)  # the session before is Monday 12-07
WED_OPEN = datetime(2026, 12, 9, 9, 30, 10, tzinfo=NY)
BETAS = {"AAA": 0.5, "BBB": 2.0, "CCC": 1.0, "DDD": 1.5, "EEE": 0.2, "FFF": -1.0}


def daily(moves, days, start=100.0):
    out, close = [], start
    for day, move in zip(days, moves, strict=True):
        close *= 1 + move
        out.append({"date": day, "open": close, "high": close * 1.01, "low": close * 0.99, "close": close})  # fmt: skip
    return out


TODAY = TUE.date()


def market(broker, today=TODAY, place=0.1, vix=24.0):
    """61 sessions and more of SPY and of stocks that move BETAS times as much."""
    days = lcr.sessions_before(today, 70)
    rng = random.Random(3)
    moves = [rng.gauss(0, 0.01) for _ in days]
    spy = daily(moves, days)
    spy[-1] |= {"low": 100.0, "high": 110.0, "close": 100.0 + 10 * place}
    moves[-1] = spy[-1]["close"] / spy[-2]["close"] - 1
    broker.history["SPY"] = spy
    broker.history["VIX"] = [{"date": d, "close": 15.0} for d in days[-9:-1]] + [{"date": days[-1], "close": vix}]  # fmt: skip
    for s, b in BETAS.items():
        broker.history[s] = daily([b * m for m in moves], days)
        broker.quotes[s] = {"symbol": s, "bid": 99.98, "ask": 100.0, "last": 99.99, "spread_pct": 0.0002}  # fmt: skip


@pytest.fixture
def algo(broker, monkeypatch):
    now = [TUE]
    for name, value in (("SYMBOLS", list(BETAS)), ("PLACES", 2), ("NOTIONAL", 2000.0)):
        monkeypatch.setattr(lcr, name, value)
    monkeypatch.setattr(lcr, "now_ny", lambda: now[0])
    a = lcr.LowCloseReboundAlgo()
    a.backend.http = broker.client()
    a.now = now
    market(broker)
    return a


def cycles(algo, n=1, at=None):
    if at:
        algo.now[0] = at

    async def go():
        for _ in range(n):
            await algo._cycle()

    asyncio.run(go())


def sent(broker):
    return [(o["action"], o["symbol"], o["quantity"]) for o in broker.orders_of("limit")]


def hold(broker, algo, symbol, shares=20):
    broker.positions[symbol] = {"symbol": symbol, "position": shares, "avgCost": 100.0}
    algo.backend.ledger.add(symbol, shares)


def fill(side, symbol, at):
    return {"symbol": symbol, "side": side, "shares": 20.0, "price": 100.0, "orderRef": lcr.ORDER_REF, "time": at.isoformat()}  # fmt: skip


# ---- what it reads


def test_beta_is_the_slope_on_the_markets_returns():
    days = lcr.sessions_before(TUE.date(), 61)
    rng = random.Random(1)
    moves = [rng.gauss(0, 0.01) for _ in days]
    spy = lcr.by_day(daily(moves, days))
    stock = daily([1.7 * m + 0.001 for m in moves], days)
    assert lcr.beta(lcr.by_day(stock), spy, days) == pytest.approx(1.7)
    assert lcr.beta(lcr.by_day(stock[-41:]), spy, days) is not None  # 40 returns
    assert lcr.beta(lcr.by_day(stock[-40:]), spy, days) is None  # 39
    assert lcr.beta(lcr.by_day(stock[:-1]), spy, days) is None  # yesterday's close is missing
    older = daily([-5 * m for m in moves], lcr.sessions_before(date(2026, 8, 3), 61))
    assert lcr.beta(lcr.by_day(older + stock), spy, days) == pytest.approx(1.7)  # 60 days only


def test_beta_matches_the_research_formula_with_missing_days():
    """sum(r x (m - mean)) / sum((m - mean)^2): the mean and the divisor over all 60 market days."""
    days = lcr.sessions_before(TUE.date(), 61)
    rng = random.Random(2)
    m = [rng.gauss(0, 0.01) for _ in days]
    r = [rng.gauss(0, 0.02) for _ in days]
    stock = lcr.by_day(daily(r, days))
    del stock[days[30]]  # its return and the next one's are gone
    mean = sum(m[1:]) / 60
    want = sum((m[i] - mean) * r[i] for i in range(1, 61) if i not in (30, 31))
    want /= sum((x - mean) ** 2 for x in m[1:])
    assert lcr.beta(stock, lcr.by_day(daily(m, days)), days) == pytest.approx(want)


@pytest.mark.parametrize(
    ("bar", "place"),
    [
        ({"high": 110, "low": 100, "close": 102.5}, 0.25),
        ({"high": 100, "low": 100, "close": 100}, None),
        ({"high": None, "low": 100, "close": 100}, None),
        (None, None),
    ],
)
def test_the_close_in_the_days_range(bar, place):
    assert lcr.place_in_range(bar) == place


# ---- the purchase


def test_it_buys_the_highest_betas_once(broker, algo):
    cycles(algo, 3)
    assert sent(broker) == [("BUY", "BBB", 19), ("BUY", "DDD", 19)]  # $2,000 at 100.05


@pytest.mark.parametrize(
    ("place", "vix", "buys"), [(0.24, 20.0, 2), (0.26, 30.0, 0), (0.25, 30.0, 0), (0.1, 19.9, 0)]
)
def test_it_needs_a_low_close_and_a_nervous_market(broker, algo, place, vix, buys):
    market(broker, place=place, vix=vix)
    cycles(algo, 2)
    assert len(sent(broker)) == buys


def test_todays_forming_bars_are_not_yesterday(broker, algo):
    market(broker, place=0.9)
    broker.history["SPY"].append({"date": "2026-12-08", "open": 1, "high": 110.0, "low": 100.0, "close": 100.1})  # fmt: skip
    cycles(algo, 2)
    assert sent(broker) == []


@pytest.mark.parametrize("missing", ["SPY", "VIX"])
def test_without_yesterdays_bar_it_waits_and_asks_again(broker, algo, missing):
    kept = broker.history[missing]
    broker.history[missing] = kept[:-1]
    cycles(algo, 2)
    assert sent(broker) == []
    broker.history[missing] = kept
    cycles(algo, 1, TUE.replace(minute=20))
    assert len(sent(broker)) == 2


def test_an_unread_stock_is_asked_again_before_the_next_best_is_taken(broker, algo):
    kept = broker.history.pop("BBB")
    cycles(algo, 2)
    assert sent(broker) == []
    broker.history["BBB"] = kept
    cycles(algo)
    assert [s for _, s, _ in sent(broker)] == ["BBB", "DDD"]


@pytest.mark.parametrize(
    ("gone", "buys"), [(["BBB"], ["DDD", "CCC"]), (["BBB", "CCC"], [])], ids=["one", "two"]
)
def test_from_five_past_ten_most_of_them_are_enough(broker, algo, gone, buys):
    for s in gone:
        del broker.history[s]
    cycles(algo, 2, TUE.replace(minute=4))
    assert sent(broker) == []
    cycles(algo, 2, TUE.replace(minute=5))
    assert [s for _, s, _ in sent(broker)] == buys


def test_only_what_is_missing_is_read_again(broker, algo):
    kept = broker.history.pop("BBB")
    cycles(algo, 4, TUE.replace(hour=9, minute=45))
    broker.history["BBB"] = kept
    cycles(algo, 4, TUE)
    paths = [str(r.url.path) for r in broker.requests]
    assert paths.count("/market/history/AAA") == 1 and paths.count("/market/history/BBB") == 5


@pytest.mark.parametrize(
    ("at", "buys"), [((9, 59, 50), 0), ((10, 0, 0), 2), ((10, 29, 50), 2), ((10, 30, 0), 0)]
)
def test_the_window(broker, algo, at, buys):
    h, m, s = at
    cycles(algo, 2, TUE.replace(hour=h, minute=m, second=s))
    assert len(sent(broker)) == buys


def test_a_wide_book_waits_the_others_dont(broker, algo):
    tight = broker.quotes["BBB"]
    broker.quotes["BBB"] = tight | {"ask": 100.6, "spread_pct": 0.006}
    cycles(algo, 2)
    assert sent(broker) == [("BUY", "DDD", 19)]
    broker.quotes["BBB"] = tight
    cycles(algo, 2, TUE.replace(minute=5))
    assert sent(broker) == [("BUY", "DDD", 19), ("BUY", "BBB", 19)]


def test_nothing_on_delayed_prices(broker, algo):
    broker.data_live = False
    cycles(algo, 2)
    assert sent(broker) == []


def test_a_restart_buys_only_what_the_day_still_lacks(broker, algo):
    """BBB was bought and stopped by hand since: the fills say it, the positions don't."""
    broker.executions = [fill("BOT", "BBB", TUE), fill("SLD", "BBB", TUE)]
    cycles(algo, 2, TUE.replace(minute=10))
    assert sent(broker) == [("BUY", "DDD", 19)]


@pytest.mark.parametrize("what", ["executions", "owned_positions"])
def test_unreadable_is_not_empty(broker, algo, monkeypatch, what):
    hold(broker, algo, "BBB")

    async def none():
        return None

    monkeypatch.setattr(algo.backend, what, none)
    cycles(algo, 2)
    cycles(algo, 2, WED_OPEN)
    assert sent(broker) == []


# ---- the sale


def test_sold_at_the_next_open_and_not_before(broker, algo):
    hold(broker, algo, "BBB")
    broker.executions = [fill("BOT", "BBB", TUE)]
    cycles(algo, 1, TUE.replace(hour=15, minute=59))  # its own day, also after a restart
    cycles(algo, 1, WED_OPEN - timedelta(minutes=1))
    assert sent(broker) == []
    broker.quotes["BBB"] |= {"ask": 101.0, "spread_pct": 0.01}  # a sale doesn't wait for the spread
    cycles(algo, 2, WED_OPEN)
    assert sent(broker) == [("SELL", "BBB", 20)]


def test_a_partial_sale_goes_on_with_the_rest(broker, algo):
    hold(broker, algo, "BBB")
    broker.fill_qty = 5
    cycles(algo, 1, WED_OPEN)
    broker.fill_qty = None
    cycles(algo, 2)
    assert sent(broker) == [("SELL", "BBB", 20), ("SELL", "BBB", 15)]


def test_signals_on_two_days_running_sell_and_buy_again(broker, algo):
    cycles(algo)
    market(broker, today=WED_OPEN.date())
    broker.executions = [fill("BOT", "BBB", TUE), fill("BOT", "DDD", TUE)]
    cycles(algo, 2, WED_OPEN)
    cycles(algo, 2, WED_OPEN.replace(hour=10, minute=0))
    assert [(a, s) for a, s, _ in sent(broker)] == [
        ("BUY", "BBB"), ("BUY", "DDD"), ("SELL", "BBB"), ("SELL", "DDD"), ("BUY", "BBB"), ("BUY", "DDD")
    ]  # fmt: skip


def test_not_bought_on_top_of_a_sale_that_hasnt_filled(broker, algo):
    hold(broker, algo, "BBB")
    broker.fill_all = False
    cycles(algo)
    assert [(a, s) for a, s, _ in sent(broker)] == [("SELL", "BBB"), ("BUY", "DDD")]


def test_flatten_sells_after_hours_too(broker, algo):
    hold(broker, algo, "BBB")
    algo.now[0] = TUE.replace(hour=17)
    asyncio.run(algo.flatten_owned())
    [order] = broker.orders_of("limit")
    assert (order["action"], order["quantity"], order["outside_rth"]) == ("SELL", 20, True)


def test_shares_bought_by_hand_stay(broker, algo):
    broker.positions["BBB"] = {"symbol": "BBB", "position": 50, "avgCost": 100.0}
    algo.backend.ledger.add("BBB", 20)
    cycles(algo, 2, WED_OPEN)
    assert sent(broker) == [("SELL", "BBB", 20)]


def test_the_vix_is_asked_for_as_an_index(broker, algo, monkeypatch):
    asked = []

    async def get(path, params=None, **_):
        asked.append((path, (params or {}).get("index")))

    monkeypatch.setattr(algo.backend, "get", get)
    assert asyncio.run(algo._signal(TUE.date())) is None
    assert asked == [("/market/history/SPY", None), ("/market/history/VIX", "CBOE")]


# ---- whole simulated days (made-up prices), nights included

STOCKS = ["AAA", "BBB", "CCC", "DDD"]


def replay(tmp_path_factory, seed, **sim):
    """Eight days of which each follows a "low close" (LOW_PART above 1) with VIX at 25."""
    store = DataStore(str(tmp_path_factory.mktemp("low_close") / "gen"))
    fetch.generate(store, ["SPY", *STOCKS], 8, date(2026, 11, 24), seed=seed, say=lambda _: None)
    days = store.days()
    vix = {"open": 25.0, "high": 25.0, "low": 25.0, "close": 25.0, "volume": 0.0}
    store.save(
        "VIX", [{"date": str(d), **vix} for d in (*lcr.sessions_before(days[0], 1), *days)], "1day"
    )
    (label, start, end) = runner.windows(store, days[0], days[-1], (time(9, 25), time(16, 5)), True)[0]  # fmt: skip
    task = {"algo": "low_close_rebound", "data_dir": store.root, "label": label, "start": start, "end": end}  # fmt: skip
    rule = {"SYMBOLS": STOCKS, "PLACES": 2, "LOW_PART": 2.0}
    r = runner.run_window(task | {"overrides": rule | sim})
    assert r["error"] is None, r["error"]
    return [str(d) for d in days], r


def ny(stamp):
    return datetime.fromisoformat(stamp).astimezone(NY)


def test_every_night_sold_at_the_open_and_bought_again_at_ten(tmp_path_factory):
    days, r = replay(tmp_path_factory, 3)
    assert len(r["trades"]) == 2 * (len(days) - 1) and len(r["open"]) == 2
    for t in r["trades"]:
        a, b = ny(t["entry_time"]), ny(t["exit_time"])
        assert days.index(str(b.date())) == days.index(str(a.date())) + 1
        assert time(10, 0) <= a.time() < time(10, 1) and time(9, 30) <= b.time() < time(9, 31)
        assert t["ref"] == "algo:low_close_rebound" and t["shares"] * t["entry_price"] <= 2010


@pytest.mark.parametrize("seed", [3, 7])
def test_failing_requests_and_restarts_never_buy_twice_or_forget_a_sale(tmp_path_factory, seed):
    days, r = replay(tmp_path_factory, seed, **{"sim.fail": 0.05, "sim.restarts": 8, "sim.seed": seed})  # fmt: skip
    assert r["starts"] == 9 and r["failed"] >= 10, "nothing went wrong: this tests nothing"
    bought = [(str(ny(t["entry_time"]).date()), t["symbol"]) for t in r["trades"] + r["open"]]
    for day in days:
        assert len({s for d, s in bought if d == day}) <= 2, "more places than allowed"
    for t in r["trades"] + r["open"]:
        assert t["side"] == "long" and t["shares"] * t["entry_price"] <= 2010
    for t in r["trades"]:
        assert days.index(str(ny(t["exit_time"]).date())) == days.index(str(ny(t["entry_time"]).date())) + 1  # fmt: skip
    assert {str(ny(t["entry_time"]).date()) for t in r["open"]} <= {days[-1]}
    assert r["working"] == []
