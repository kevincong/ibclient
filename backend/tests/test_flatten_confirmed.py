"""An end-of-day flatten keeps the stop until its close is accepted, and books an
exit only once the account is flat.

2026-11-24: TWS had no link to IB's servers at 15:55. ORB and gap continuation
cancelled their stops, sent market closes that TWS queued, booked seven exits,
and the orders were left to fire at the next open."""

import asyncio
from datetime import datetime, timedelta

import gap_continuation_algo as gap
import opening_range_breakout_algo as orb
import pytest
import top_trade_rate_algo as ttr

from app.core.market_calendar import NY

EOD = datetime(2026, 11, 24, 15, 56, tzinfo=NY)
MORNING = datetime(2026, 11, 24, 10, 5, tzinfo=NY)


def _orb(now):
    algo = orb.OpeningRangeBreakoutAlgo()
    algo.active["ABC"] = orb.ActivePosition(
        symbol="ABC", shares=7, entry_price=100.0, entry_time=now, stop_price=98.0,
        hard_stop_id=50, last_market_price=101.0,
    )  # fmt: skip
    return algo, algo.active


def _gap(now):
    algo = gap.GapContinuationAlgo()
    algo.active["ABC"] = gap.ActivePosition(
        symbol="ABC", side=1, shares=7, entry_price=100.0, entry_time=now, stop_price=98.0,
        stop_id=50, last_market_price=101.0,
    )  # fmt: skip
    return algo, algo.active


def _ttr(now):
    algo = ttr.TopTradeRateAlgo()
    algo.active_positions["ABC"] = ttr.ActivePosition(
        symbol="ABC", shares=7, entry_price=100.0, entry_time=now, last_market_price=101.0,
        hard_stop_id=50,
    )  # fmt: skip
    return algo, algo.active_positions


CASES = [(orb, _orb), (gap, _gap), (ttr, _ttr)]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    import utils.client as client

    monkeypatch.setattr(client, "CLOSE_POLL_SECONDS", 0.01)
    confirm = client.BackendClient.close_confirmed
    monkeypatch.setattr(
        client.BackendClient, "close_confirmed", lambda self, s: confirm(self, s, timeout=0.05)
    )


@pytest.mark.parametrize("module, make", CASES, ids=["orb", "gap", "ttr"])
def test_flatten_keeps_the_stop_until_the_close_is_accepted(broker, monkeypatch, module, make):
    monkeypatch.setattr(module, "now_ny", lambda: EOD)
    algo, active = make(EOD - timedelta(hours=2))
    algo.backend.http = broker.client()
    broker.positions["ABC"] = {"symbol": "ABC", "position": 7, "marketPrice": 101.0}

    async def run():
        broker.close_mode = "refuse"  # offline: nothing can be sent
        await algo._flatten_all()
        assert broker.closes == ["ABC"] and broker.cancelled == [], "gave up the stop"
        assert "ABC" in active

        broker.close_mode = "accept"  # working, not filled: not an exit yet
        await algo._flatten_all()
        assert "ABC" in active, "booked an exit the account hasn't made"
        assert broker.cancelled == []  # the backend replaces the exits itself

        broker.positions.pop("ABC")  # it fills
        await algo._flatten_all()
        assert "ABC" not in active
        assert len(broker.closes) == 2, "sent another close for a flat symbol"
        await algo.backend.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("module, make", CASES, ids=["orb", "gap", "ttr"])
def test_flatten_closes_and_books_in_one_pass_when_it_fills(broker, monkeypatch, module, make):
    monkeypatch.setattr(module, "now_ny", lambda: EOD)
    algo, active = make(EOD - timedelta(hours=2))
    algo.backend.http = broker.client()
    broker.positions["ABC"] = {"symbol": "ABC", "position": 7, "marketPrice": 101.0}

    async def run():
        await algo._flatten_all()
        assert not active and "ABC" not in broker.positions and broker.closes == ["ABC"]
        assert 50 in broker.cancelled  # whatever is left of the old stop
        await algo.backend.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("module, make", CASES[:2], ids=["orb", "gap"])
def test_a_position_carried_over_is_closed_at_the_next_open(broker, monkeypatch, module, make):
    """Intraday algos hold nothing overnight on purpose: their DAY stops are gone
    by morning, so a leftover is closed rather than managed."""
    monkeypatch.setattr(module, "now_ny", lambda: MORNING)
    algo, active = make(MORNING - timedelta(days=1))
    algo.backend.http = broker.client()
    broker.positions["ABC"] = {"symbol": "ABC", "position": 7, "marketPrice": 101.0}

    async def run():
        await algo._cycle()
        assert broker.closes == ["ABC"] and not active
        await algo.backend.aclose()

    asyncio.run(run())


def test_unknown_positions_are_not_flat(broker, monkeypatch):
    monkeypatch.setattr(orb, "now_ny", lambda: EOD)
    algo, active = _orb(EOD - timedelta(hours=2))
    algo.backend.http = broker.client()

    async def unknown():
        return None

    monkeypatch.setattr(algo.backend, "positions_or_none", unknown)
    asyncio.run(algo._flatten_all())
    assert "ABC" in active and broker.closes == [] and broker.cancelled == []


@pytest.mark.parametrize("module, make", CASES[:2], ids=["orb", "gap"])
def test_a_fraction_held_by_hand_doesnt_keep_the_algo_flattening(broker, monkeypatch, module, make):
    """IB takes no fractional order from the API: a 0.5 share left in the symbol
    never goes away, and would block the algo's whole next day."""
    monkeypatch.setattr(module, "now_ny", lambda: MORNING)
    algo, active = make(MORNING - timedelta(days=1))
    algo.backend.http = broker.client()
    broker.positions["ABC"] = {"symbol": "ABC", "position": 0.5, "marketPrice": 101.0}

    async def run():
        await algo._flatten_all()
        assert not active and not algo._carried_over()
        assert broker.closes == []  # nothing whole left to close
        await algo.backend.aclose()

    asyncio.run(run())


def test_flat_means_no_whole_share():
    from utils.client import is_flat

    assert is_flat(None) and is_flat({"position": 0}) and is_flat({"position": -0.4})
    assert not is_flat({"position": 1}) and not is_flat({"position": -3.5})
