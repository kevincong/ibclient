"""Failing steps, continued (see test_failed_steps.py): top trade rate's stops and software exits, SOXL/SOXS and
its disaster stop, and what keeps the news algo from buying."""

from datetime import UTC, timedelta

import pytest

from tests.algo_shared.test_algos import FAKE_NOW, _ttr_algo
from tests.algo_shared.test_failed_steps import Refusing, broker, do, hold  # noqa: F401 - broker is the fixture

# ruff: noqa: F811 - the tests take the imported fixture as an argument


@pytest.fixture
def ttr(broker, monkeypatch):
    """10 ABC bought at 50 with a 2% stop (1R = $1), the broker stop at 49."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    hold(broker, algo, "ABC", 10, 50.0, 50.6)
    pos = tt.ActivePosition(
        symbol="ABC", shares=10, entry_price=50.0, entry_time=FAKE_NOW, stop_pct=0.02,
        last_market_price=50.6, hard_stop_id=77,
    )  # fmt: skip
    pos.high_price = 50.6
    algo.active_positions["ABC"] = pos
    algo.tt = tt
    return algo, pos


def test_ttr_puts_the_old_stop_back_when_the_tighter_one_is_refused(broker, ttr):
    algo, pos = ttr
    broker.refuse = ["/orders/stop"]
    do(algo, lambda: algo._move_stop(pos, 50.25))
    assert broker.sent() == [("stop", 10, 50.25), ("stop", 10, 49.0)]
    assert broker.cancelled[:1] == [77] and pos.hard_stop_id not in (None, 77)
    assert pos.stop_level() == 49.0 and not pos.breakeven_moved


def test_ttr_tries_again_next_pass_when_neither_stop_was_taken(broker, ttr):
    algo, pos = ttr
    broker.refuse = ["/orders/stop", "/orders/stop"]
    do(algo, lambda: algo._manage_ladder(pos, 0.012))
    assert pos.hard_stop_id is None  # nothing at the broker: this must not last
    algo.backend.http = broker.client()
    do(algo, lambda: algo._manage_ladder(pos, 0.012))
    assert pos.hard_stop_id is not None and broker.sent()[-1] == ("stop", 10, 50.25)


def test_ttr_moves_nothing_while_the_old_stop_may_still_work(broker, ttr):
    algo, pos = ttr
    broker.status[77] = "Submitted"  # IB doesn't confirm the cancel
    broker.cancel_ends[77] = ("PendingCancel", 0)
    do(algo, lambda: algo._move_stop(pos, 50.25))
    assert broker.sent() == [] and pos.hard_stop_id == 77


@pytest.mark.parametrize("step", ["the ladder's stop", "the trail"])
def test_ttr_cancels_a_take_profit_with_the_stop_it_replaces(broker, ttr, step):
    """The new exit stands alone: a take-profit left behind would sell shares the stop also covers."""
    algo, pos = ttr
    pos.tp_id, pos.tp_remaining = 78, 5
    broker.orders.append(
        {"symbol": "ABC", "action": "SELL", "quantity": 5, "_kind": "limit", "orderId": 78}
    )
    if step == "the trail":
        pos.high_price = pos.last_market_price = 51.6  # +1.6R
        do(algo, lambda: algo._manage_ladder(pos, 0.032))
        assert broker.sent()[-1][0] == "trailing-stop"
    else:
        do(algo, lambda: algo._manage_ladder(pos, 0.012))
        assert broker.sent()[-1] == ("stop", 10, 50.25)
    assert set(broker.cancelled) >= {77, 78} and (pos.tp_id, pos.tp_remaining) == (None, 0)


@pytest.mark.parametrize("refused", [False, True])
def test_ttr_hands_its_software_stop_to_the_broker_at_the_open(broker, ttr, refused):
    algo, pos = ttr
    pos.hard_stop_id, pos.soft, pos.soft_stop = None, True, 50.2
    broker.refuse = ["/orders/stop"] if refused else []
    do(algo, lambda: algo._harden(pos))
    assert broker.sent() == [("stop", 10, 50.2)]
    assert (
        pos.soft is refused and (pos.hard_stop_id is None) is refused
    )  # refused: software goes on


def test_ttr_sells_in_software_at_the_last_price_it_knows_and_never_without_one(broker, ttr):
    algo, pos = ttr
    pos.soft, pos.soft_stop = True, 51.0
    broker.quotes["ABC"] = {"symbol": "ABC", "bid": None, "ask": None, "last": None}
    pos.last_market_price = 0.0
    do(
        algo,
        lambda: algo._manage_soft(pos, "EXT", 10),
        lambda: algo._soft_sell(pos, 10, "soft-stop", "EXT"),
    )
    assert broker.sent() == [] and "ABC" in algo.active_positions
    broker.quotes["ABC"] = {"symbol": "ABC", "bid": 50.0, "ask": 50.1, "last": 50.0, "live": False}
    algo.backend.http = broker.client()
    do(algo, lambda: algo._manage_soft(pos, "EXT", 10))
    assert broker.sent() == []  # delayed: it acts on nothing
    pos.last_market_price = 50.4
    broker.quotes["ABC"] = {"symbol": "ABC", "bid": None, "ask": None, "last": None}
    algo.backend.http = broker.client()
    do(algo, lambda: algo._manage_soft(pos, "EXT", 6))
    assert [(k, n) for k, n, _ in broker.sent()] == [("limit", 6)]  # 4 were sold elsewhere


@pytest.mark.parametrize("why", ["unfilled", "inside the costs", "refused"])
def test_ttr_without_the_ladder_keeps_a_stop_when_the_mini_profit_fails(
    broker, ttr, monkeypatch, why
):
    algo, pos = ttr
    monkeypatch.setattr(algo.tt, "SCALE_OUT_FRACTION", 0.5)
    monkeypatch.setattr(algo.tt, "SCALE_OUT_MIN_PROFIT", 0.0, raising=False)
    monkeypatch.setattr(algo.tt, "scale_out_qty", lambda shares, gain: 5)
    if why == "unfilled":
        broker.fill_all = False
    elif why == "inside the costs":
        pos.last_market_price = 50.01
    else:
        broker.refuse = ["/orders/stop"]
    do(algo, lambda: algo._bank_mini_profit(pos, 0.012))
    kinds = [(k, n) for k, n, _ in broker.sent()]
    left = 10 if why == "unfilled" else 5
    assert pos.shares == left and kinds[-1] == ("stop", left) and pos.hard_stop_id not in (None, 77)
    assert broker.sent()[-1][2] == 49.0 and not pos.breakeven_moved


def test_ttr_banks_half_and_stops_the_rest_at_break_even(broker, ttr, monkeypatch):
    algo, pos = ttr
    monkeypatch.setattr(algo.tt, "scale_out_qty", lambda shares, gain: 5)
    do(algo, lambda: algo._bank_mini_profit(pos, 0.012))
    assert [(k, n) for k, n, _ in broker.sent()] == [("limit", 5), ("stop", 5)]
    assert broker.sent()[-1][2] == pytest.approx(pos.breakeven_level()) and pos.breakeven_moved


def test_ttr_counts_its_own_shares_when_positions_cannot_be_read(broker, ttr):
    algo, pos = ttr
    got = []

    async def held():
        got.append(await algo._held_shares(pos))

    broker.positions["ABC"]["position"] = 4
    do(algo, held)
    broker.positions_fail = True
    algo.backend.http = broker.client()
    do(algo, held)
    assert got == [4, 10]  # unknown isn't flat


@pytest.mark.parametrize("why", ["delayed", "wide", "no fill"])
def test_ttr_opens_nothing_outside_regular_hours_on(broker, ttr, why):
    algo, _ = ttr
    broker.quotes["XYZ"] = {
        "symbol": "XYZ", "bid": 19.99, "ask": 20.01, "last": 20.0, "spread_pct": 0.05 if why == "wide" else 0.001,
        "live": why != "delayed", "data_type": "delayed",
    }  # fmt: skip
    broker.fill_all = why != "no fill"
    do(algo, lambda: algo._open_soft("XYZ", 5, 20.0, 0.01, "EXT", None, None))
    assert "XYZ" not in algo.active_positions
    assert len(broker.sent()) == (1 if why == "no fill" else 0)


# ---- SOXL / SOXS


@pytest.fixture
def soxl(broker, monkeypatch):
    import soxl_after_fall_algo as sx

    monkeypatch.setattr(sx, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(sx, "CANCEL_CONFIRM_SECONDS", 1.0)
    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()
    hold(broker, algo, "SOXL", 30, 30.0, 31.0)
    return sx, algo


@pytest.mark.parametrize(
    ("ends", "said"),
    [(("Filled", 30), "filled"), (("Cancelled", 0), "none"), (("PendingCancel", 0), "working")],
)
def test_soxl_knows_what_became_of_the_stop_it_cancels(broker, soxl, ends, said):
    """ "filled": it sold the position already; "working": it may still, so nothing else may sell."""
    _, algo = soxl
    broker.cancel_ends[77], got = ends, []
    algo._dstop = {"id": 77, "symbol": "SOXL", "shares": 30, "stop": 28.0}

    async def cancel():
        got.append(await algo._cancel_disaster_stop())

    do(algo, cancel)
    assert got == [said] and (algo._dstop is None) is (said != "working")


@pytest.mark.parametrize("why", ["no price", "one share is too much", "already full"])
def test_soxl_buys_nothing_when(broker, soxl, monkeypatch, why):
    sx, algo = soxl
    broker.quotes["SOXL"] = {
        "symbol": "SOXL",
        "bid": 30.99,
        "ask": 31.0,
        "last": 31.0,
        "spread_pct": 0.0003,
    }
    if why == "no price":
        broker.quotes.clear()
        broker.prices.clear() if hasattr(broker, "prices") else None
    elif why == "one share is too much":
        monkeypatch.setattr(sx, "TARGET_NOTIONAL", 20.0)
    else:
        monkeypatch.setattr(sx, "TARGET_NOTIONAL", 31.0 * 30)
    do(algo, lambda: algo._enter("SOXL", "RTH"))
    assert broker.sent() == []


# ---- news


@pytest.fixture
def news(broker, monkeypatch):
    import news_algo as ns

    monkeypatch.setattr(ns, "now_ny", lambda: FAKE_NOW)
    algo = ns.NewsSentimentAlgo()
    algo.backend.http = broker.client()
    algo.backend._data_checked_at = float("-inf")
    broker.quotes["AAPL"] = {
        "symbol": "AAPL",
        "bid": 99.95,
        "ask": 100.0,
        "last": 100.0,
        "spread_pct": 0.0005,
    }
    return ns, algo


@pytest.mark.parametrize(
    "why", ["delayed", "wide", "no price", "one share is too much", "no fill", "refused"]
)
def test_news_buys_nothing_when(broker, news, monkeypatch, why):
    ns, algo = news
    if why == "delayed":
        broker.data_live = False
    elif why == "wide":
        broker.quotes["AAPL"]["spread_pct"] = ns.MAX_SPREAD_PCT * 2
    elif why == "no price":
        broker.quotes.clear()
    elif why == "one share is too much":
        monkeypatch.setattr(ns, "TARGET_NOTIONAL", 50.0)
    elif why == "no fill":
        broker.fill_all = False
    else:
        broker.refuse = ["/orders/limit"]
    do(algo, lambda: algo._enter("AAPL", "RTH", 5))
    assert algo.active == {} and len(broker.sent()) == (1 if why in ("no fill", "refused") else 0)


@pytest.mark.parametrize("size", [1.0, 0.5])
def test_news_buys_once_it_can(broker, news, size):
    ns, algo = news
    broker.sizes["news_sentiment"] = size
    do(algo, lambda: algo._enter("AAPL", "RTH", 5))
    ((kind, shares, limit),) = broker.sent()
    assert kind == "limit" and shares == int(ns.TARGET_NOTIONAL * size // limit) and limit > 100.0
    assert algo.active["AAPL"].shares == shares


def test_news_prices_off_the_last_trade_without_a_touch(broker, news):
    ns, algo = news
    broker.quotes["AAPL"] = {
        "symbol": "AAPL",
        "bid": None,
        "ask": None,
        "last": 100.0,
        "spread_pct": None,
    }
    got = []

    async def prices():
        for side in ("BUY", "SELL"):
            got.append(await algo._marketable_limit("AAPL", side, "EXT"))

    do(algo, prices)
    assert got == [
        round(100 * (1 + ns.LIMIT_SLIPPAGE_PCT), 2),
        round(100 * (1 - ns.LIMIT_SLIPPAGE_PCT), 2),
    ]


def test_news_acts_once_on_a_story_and_only_on_fresh_ones(broker, news, monkeypatch):
    ns, algo = news
    monkeypatch.setattr(ns, "SYMBOLS", ["AAPL"])
    fresh, old = (str((FAKE_NOW - timedelta(minutes=m)).astimezone(UTC)) for m in (5, 300))
    good = "Apple beats earnings estimates, raises guidance"
    story = lambda i, at, text: {"articleId": f"a{i}", "time": at, "headline": text}  # noqa: E731
    feed = [story(1, fresh, good)]

    async def headlines(symbol, total_results=0, **_):
        return feed

    monkeypatch.setattr(algo.backend, "news_headlines", headlines)
    scores = []

    async def poll():
        scores.append(await algo._poll_symbol_news("AAPL"))

    do(algo, algo._baseline_seen, poll)
    assert scores == [0]  # it was there before the start
    feed = [story(2, old, good), story(3, fresh, "Apple to hold its annual meeting")]
    do(algo, poll)
    assert scores == [0, 0]
    feed = [story(4, fresh, good)]
    do(algo, poll, poll)
    assert scores[2] > 0 and scores[3] == 0


def test_a_headline_without_a_zone_is_in_utc_and_one_without_a_time_is_fresh(news):
    ns, algo = news
    ago = lambda **t: {"time": f"{(FAKE_NOW - timedelta(**t)).astimezone(UTC):%Y-%m-%d %H:%M:%S.0}"}  # noqa: E731
    assert algo._is_fresh(ago(minutes=5)) and algo._is_fresh({"time": "yesterday"})
    assert not algo._is_fresh(
        ago(minutes=ns.LOOKBACK_MINUTES + 10)
    )  # as New York time it'd lie ahead


def test_a_failed_exit_is_kept_for_the_next_cycle(broker, news):
    ns, algo = news
    hold(broker, algo, "AAPL", 10, 100.0, 90.0)
    algo.active["AAPL"] = ns.ActivePosition(
        symbol="AAPL",
        shares=10,
        entry_price=100.0,
        entry_time=FAKE_NOW,
        last_market_price=100.0,
        high_water=100.0,
    )
    broker.fill_all = False
    do(algo, algo._monitor)
    assert algo.active["AAPL"].pending_exit
    broker.fill_all = True
    broker.quotes["AAPL"] |= {
        "bid": 120.0,
        "ask": 120.1,
        "last": 120.0,
    }  # it recovered: sold all the same
    algo.backend.http = broker.client()
    do(algo, algo._monitor)
    assert algo.active == {} and [k for k, *_ in broker.sent()] == ["limit", "limit"]
