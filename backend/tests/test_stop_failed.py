"""A broker stop that doesn't fire: IB held RUBI's for a share locate on 2026-12-22 (long 164 @ 2.96,
stop 2.89) and the position rode to 1.25, -$282 on a $12 risk. The algo now closes it itself."""

import asyncio
from datetime import datetime

import gap_continuation_algo as gap
import opening_range_breakout_algo as orb
import pytest
import top_trade_rate_algo as ttr
import vwap_reversion_algo as vwap

import utils.client as client
from utils.market_hours import NY

NOW = datetime(2026, 12, 22, 11, 0, tzinfo=NY)
SYM = "RUBI"
ENTRY, STOP = 2.96, 2.89


def position(name, side):
    stop = STOP if side > 0 else round(2 * ENTRY - STOP, 2)
    if name == "ttr":
        algo = ttr.TopTradeRateAlgo()
        held = algo.active_positions
        pos = ttr.ActivePosition(SYM, 164, ENTRY, NOW, side=side, hard_stop_id=8, stop_at=stop)
    elif name == "gap":
        algo = gap.GapContinuationAlgo()
        held, pos = algo.active, gap.ActivePosition(SYM, side, 164, ENTRY, stop, NOW, stop_id=8)
    elif name == "orb":
        algo = orb.OpeningRangeBreakoutAlgo()
        held, pos = algo.active, orb.ActivePosition(SYM, 164, ENTRY, stop, NOW, hard_stop_id=8)
    else:
        algo = vwap.VwapReversionAlgo()
        held = algo.active
        pos = vwap.ActivePosition(SYM, side, 164, ENTRY, stop, NOW, hard_stop_id=8)
    held[SYM] = pos
    return algo, held, pos


@pytest.fixture
def desk(broker, monkeypatch):
    """``watch(prices, quote)``: one monitor pass per price, 10 s apart, the stop never firing."""
    t = [1000.0]
    monkeypatch.setattr(client.clock, "monotonic", lambda: t[0])
    monkeypatch.setattr(client, "CANCEL_CONFIRM_SECONDS", 0)
    for module in (ttr, gap, orb, vwap):
        monkeypatch.setattr(module, "now_ny", lambda: NOW)

    def watch(name, prices, quote=None, side=1, before=None):
        algo, held, pos = position(name, side)
        if before:
            before(pos)

        async def run():
            algo.backend.http = broker.client()
            for price in prices:
                last = quote or price
                broker.positions[SYM] = {"symbol": SYM, "secType": "STK", "position": side * 164}
                broker.positions[SYM] |= {"avgCost": ENTRY, "marketPrice": price}
                broker.quotes[SYM] = {"bid": last, "ask": last + 0.01, "last": last}
                broker.quotes[SYM]["spread_pct"] = 0.003
                if name == "ttr":
                    await algo.monitor_positions()
                else:
                    await algo._monitor(await algo.backend.positions())
                t[0] += 10
                if SYM not in held:
                    return

        asyncio.run(run())
        return held, broker.positions

    return watch


ALGOS = ["ttr", "gap", "orb", "vwap"]


@pytest.mark.parametrize("name", ALGOS)
def test_a_position_past_a_stop_that_never_fires_is_closed(desk, broker, name, capsys):
    held, positions = desk(name, [2.6, 2.4, 2.2])
    assert SYM not in held and SYM not in positions
    assert 8 in broker.cancelled  # never a second sell beside the stop
    assert "stop error" in capsys.readouterr().out  # an alert on Discord


@pytest.mark.parametrize("name", ["ttr", "gap"])
def test_a_short_is_closed_the_same_way(desk, name):
    held, positions = desk(name, [3.3, 3.5, 3.7], side=-1)
    assert SYM not in held and SYM not in positions


@pytest.mark.parametrize("name", ALGOS)
@pytest.mark.parametrize(
    "prices, quote",
    [
        ([2.6, 2.4], None),  # 10 s: the stop may be filling, its report on the way
        ([2.6, 2.95, 2.6, 2.6], None),  # back above the stop in between
        ([2.88] * 5, None),  # a cent past it
        ([2.6] * 5, 2.95),  # a stale position price: the live quote is above the stop
    ],
)
def test_the_stop_is_left_to_work(desk, broker, name, prices, quote):
    held, _ = desk(name, prices, quote)
    assert SYM in held and broker.cancelled == []


def test_gaps_closing_auction_order_is_left_alone(desk, broker):
    held, _ = desk("gap", [2.6] * 5, before=lambda pos: setattr(pos, "moc_id", 9))
    assert SYM in held and broker.cancelled == []


def test_no_close_while_the_market_data_is_not_live(desk, broker):
    broker.data_live = False
    held, _ = desk("orb", [2.6] * 5)
    assert SYM in held
