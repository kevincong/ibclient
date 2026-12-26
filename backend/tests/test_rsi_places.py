"""RSI pullback on a long list with a limit on how many it holds: who gets the free places, and that a sale makes one."""

import pytest
import rsi_pullback_algo as rsi
from test_daily_algos_edges import DECIDE, DIP, UP, daily, do, hold, quote, sent

from app.services.algo_service import ALGOS


def read(value, uptrend=True):
    return {"rsi": value, "uptrend": uptrend, "above_exit_ma": False, "price": 100.0}


def test_the_lowest_rsi_first_as_many_as_there_are_places():
    reads = {"B": read(5.0), "A": read(5.0), "C": read(1.0), "D": read(9.9), "E": read(10.0)}
    reads["F"] = read(0.1, uptrend=False)
    assert rsi.to_buy(reads, set(), set(), 10) == ["C", "A", "B", "D"]
    assert rsi.to_buy(reads, set(), set(), 2) == ["C", "A"]
    assert rsi.to_buy(reads, {"C", "X"}, set(), 4) == ["A", "B"], "what is held takes places"
    assert rsi.to_buy(reads, set(), {"C"}, 2) == ["A", "B"], "sold today: not bought again"
    assert rsi.to_buy(reads, {"X", "Y"}, set(), 1) == []


@pytest.fixture
def desk(broker, monkeypatch):
    """Two places, three ETFs in a dip (AA deepest), OLD held and back above its average."""
    said = []
    monkeypatch.setattr(rsi, "log", said.append)
    monkeypatch.setattr(rsi, "now_ny", lambda: DECIDE)
    monkeypatch.setattr(rsi, "MAX_POSITIONS", 2)
    monkeypatch.setattr(rsi, "SYMBOLS", ["CC", "BB", "AA", "OLD"])
    broker.history["AA"] = daily([*UP, UP[-1] - 1, UP[-1] - 9])
    broker.history["BB"] = daily([*UP[:-1], UP[-1] + 0.2, UP[-1] - 1, UP[-1] - 4])
    broker.history["CC"] = daily([*UP[:-1], UP[-1] + 0.4, UP[-1] - 0.5, UP[-1] - 3])
    broker.history["OLD"] = daily([*DIP, UP[-1] + 3])
    for symbol in rsi.SYMBOLS:
        quote(broker, symbol)
    algo = rsi.RsiPullbackAlgo()
    hold(broker, algo, "OLD", 20)
    algo.held = {"OLD": 3}
    return broker, algo, said


def test_a_sale_frees_a_place_for_the_same_days_purchases(desk):
    broker, algo, _ = desk
    order = sorted("ABC", key=lambda x: rsi.rsi([b["close"] for b in broker.history[x * 2]]))
    do(broker, algo, algo._cycle)
    assert sent(broker)[0][:2] == ("OLD", "SELL")
    assert [s[:2] for s in sent(broker)[1:]] == [(x * 2, "BUY") for x in order[:2]]
    assert set(algo.held) == {x * 2 for x in order[:2]}


def test_a_failed_sale_keeps_its_place(desk):
    broker, algo, _ = desk
    broker.quotes.pop("OLD")  # no quote: nothing can be sold this cycle
    do(broker, algo, algo._cycle)
    assert len([s for s in sent(broker) if s[1] == "BUY"]) == 1 and len(algo.held) == 2
    assert algo._decided_day is None, "it tries again"
    quote(broker, "OLD")
    do(broker, algo, algo._cycle)
    assert "OLD" not in algo.held and len(algo.held) == 2 and algo._decided_day == DECIDE.date()


def test_what_was_sold_today_isnt_bought_back_when_the_window_is_tried_again(desk):
    """Sold after its ten sessions while still in a dip; another order failed, so the day isn't done."""
    broker, algo, _ = desk
    broker.history["OLD"] = daily([*UP, UP[-1] - 1, UP[-1] - 12])  # the lowest RSI of all
    algo.held = {"OLD": rsi.MAX_HOLD_DAYS}
    broker.quotes.pop("AA")
    do(broker, algo, algo._cycle)
    assert algo._decided_day is None and "OLD" not in algo.held
    quote(broker, "AA")
    do(broker, algo, algo._cycle)
    assert [s[:2] for s in sent(broker) if s[0] == "OLD"] == [("OLD", "SELL")]
    assert algo._decided_day == DECIDE.date()


def test_yesterdays_sale_blocks_nothing_today(desk):
    broker, algo, _ = desk
    algo._sold = (DECIDE.date().replace(day=22), {"AA", "BB", "CC"})
    do(broker, algo, algo._cycle)
    assert len([s for s in sent(broker) if s[1] == "BUY"]) == 2


def test_the_paper_list_is_long_and_its_limit_pinned():
    env = next(a for a in ALGOS if a["key"] == "rsi_pullback")["run_env"]
    symbols = env["RSI_SYMBOLS"].split(",")
    assert len(symbols) == len(set(symbols)) == 34 and env["RSI_MAX_POSITIONS"] == "10"
    assert {"VOO", "QQQM"}.isdisjoint(symbols), "the dashboard's hedges"
