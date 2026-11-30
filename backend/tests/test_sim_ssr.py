"""sim.ssr: SEC Rule 201 in the simulated broker. Under the restriction a sell that opens
or adds to a short can't execute at or below the bid: it is re-priced a tick above and rests."""

import pytest
from backtest.broker import SimBroker
from backtest.synth import MarketSim, SimParams

from tests.test_backtest import OPEN, flat, make_store, order


def _market(tmp_path, bars, prev_close, prev_low=None, before_close=None, **params):
    """XYZ on 2026-11-13 with daily bars for the two sessions before it."""
    store = make_store(tmp_path, {"XYZ": bars})
    low = prev_low if prev_low is not None else prev_close
    before = before_close if before_close is not None else prev_close
    store.save(
        "XYZ",
        [
            {
                "date": "2026-11-11",
                "open": before,
                "high": before,
                "low": before,
                "close": before,
                "volume": 1e6,
            },
            {
                "date": "2026-11-12",
                "open": prev_close,
                "high": prev_close,
                "low": low,
                "close": prev_close,
                "volume": 1e6,
            },
        ],
        kind="1day",
    )
    sim = SimParams(**params)
    market = MarketSim(store, sim)
    return market, SimBroker(market, sim)


def test_the_trigger_is_the_first_regular_session_second_at_or_under_90_percent(tmp_path):
    bars = flat(3, 95.0) + flat(3, 89.0, start=3)  # 89 <= 0.9 x 100 from minute 3
    market, _ = _market(tmp_path, bars, prev_close=100.0, ssr=True)
    start = market.ssr_from("XYZ", OPEN)
    assert OPEN + 120 < start <= OPEN + 240
    assert not market.ssr("XYZ", OPEN + 60) and market.ssr("XYZ", OPEN + 300)
    calm, _ = _market(tmp_path / "c", flat(6, 95.0), prev_close=100.0, ssr=True)
    assert calm.ssr_from("XYZ", OPEN) is None


def test_a_trigger_yesterday_restricts_the_whole_day(tmp_path):
    market, _ = _market(tmp_path, flat(6, 95.0), prev_close=95.0, prev_low=88.0, before_close=100.0)
    assert market.ssr("XYZ", OPEN + 1)


def test_a_restricted_short_rests_a_tick_above_the_bid_instead_of_taking_it(tmp_path):
    bars = flat(6, 89.0) + flat(4, 89.5, start=6)
    market, broker = _market(tmp_path, bars, prev_close=100.0, ssr=True)
    bid, _ask, _ = market.quote("XYZ", OPEN + 30)
    short = broker.place(OPEN + 30, type="LMT", limit=bid - 0.05, **order(action="SELL"))
    assert short.filled == 0 and short.status == "Submitted" and short.ssr
    assert short.limit == pytest.approx(round(bid + 0.01, 2))
    mkt = broker.place(OPEN + 31, type="MKT", **order(action="SELL"))
    assert mkt.type == "LMT" and mkt.filled == 0  # a market short rests too
    broker.advance(OPEN + 590)  # the price lifts through it: filled at the re-priced limit
    assert short.status == "Filled" and short.avg == pytest.approx(short.limit)


def test_off_by_default_and_never_for_a_long_sale_or_a_cover(tmp_path):
    bars = flat(6, 89.0)
    market, broker = _market(tmp_path, bars, prev_close=100.0)  # sim.ssr off: as before
    bid, _ask, _ = market.quote("XYZ", OPEN + 30)
    assert broker.place(OPEN + 30, type="LMT", limit=bid, **order(action="SELL")).filled == 100
    market, broker = _market(tmp_path / "on", bars, prev_close=100.0, ssr=True)
    broker.place(OPEN + 10, type="MKT", **order())  # long 100 (buying is never restricted)
    bid, _ask, _ = market.quote("XYZ", OPEN + 30)
    sale = broker.place(OPEN + 30, type="LMT", limit=bid, **order(action="SELL"))
    assert sale.filled == 100 and not sale.ssr  # selling a long is not a short sale
