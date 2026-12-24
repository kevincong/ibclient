"""Stop & flatten of the algos that hold overnight (RSI pullback, dual momentum, pairs) must sell whenever
it is pressed. Until 2026-12-24 their orders lacked the outside-regular-hours flag: after 16:00 IB held them
for the next open and the flatten gave up after two minutes; the first two also refused a spread wider than
they pay to get in."""

import asyncio
import importlib
from datetime import datetime

import pytest

from app.core.market_calendar import NY

RTH, EXT = datetime(2026, 12, 23, 11, 0, tzinfo=NY), datetime(2026, 12, 23, 17, 30, tzinfo=NY)


def held(broker, algo, shares: dict[str, int], others: int = 0) -> None:
    """The algo's own shares, and ``others`` more that somebody else holds in the same account."""
    for symbol, n in shares.items():
        broker.positions[symbol] = {
            "symbol": symbol, "position": n + others, "avgCost": 99.0, "marketPrice": 100.0,
        }  # fmt: skip
        broker.quotes[symbol] = {
            "symbol": symbol, "bid": 99.7, "ask": 100.3, "last": 100.0, "spread_pct": 0.006, "live": True,
        }  # fmt: skip
        algo.backend.ledger.add(symbol, n)


def flattened(broker, algo) -> list[tuple]:
    async def run():
        await algo.flatten_owned()
        await algo.backend.aclose()

    asyncio.run(run())
    orders = broker.orders_of("limit")
    return [(o["symbol"], o["action"], o["quantity"], o["outside_rth"]) for o in orders]


@pytest.mark.parametrize(("now", "outside"), [(RTH, False), (EXT, True)], ids=["11:00", "17:30"])
@pytest.mark.parametrize(
    "name", ["rsi_pullback_algo.RsiPullbackAlgo", "etf_dual_momentum_algo.EtfDualMomentumAlgo"]
)
def test_a_fund_held_overnight_is_sold_at_any_hour_and_spread(broker, monkeypatch, name, now, outside):  # fmt: skip
    module, cls = name.split(".")
    module = importlib.import_module(module)
    monkeypatch.setattr(module, "now_ny", lambda: now)
    algo = getattr(module, cls)()
    algo.backend.http = broker.client()
    held(broker, algo, {"SPY": 12}, others=30)
    if hasattr(algo, "held"):
        algo.held = {"SPY": 3}
    else:
        algo.holding = "SPY"
    assert flattened(broker, algo) == [("SPY", "SELL", 12, outside)]  # never the others' 30
    assert broker.positions["SPY"]["position"] == 30
    assert not getattr(algo, "held", None) and not getattr(algo, "holding", None)


@pytest.mark.parametrize(("now", "outside"), [(RTH, False), (EXT, True)], ids=["11:00", "17:30"])
def test_the_pairs_and_the_stock_book_close_at_any_hour(broker, monkeypatch, now, outside):
    """Longs sold, shorts bought back, the sector hedge too: this book is held for weeks."""
    import pairs_stat_arb_algo as ps

    monkeypatch.setattr(ps, "now_ny", lambda: now)
    monkeypatch.setattr(ps, "PAIRS", [("EWA", "EWC")])
    monkeypatch.setattr(ps, "RES_ENABLED", True)
    monkeypatch.setattr(ps, "RES_UNIVERSE", {"BAC": "XLF", "GS": "XLF", "MRK": "XLV"})
    algo = ps.PairsStatArbAlgo()
    algo.backend.http = broker.client()
    held(broker, algo, {"EWA": -20, "EWC": 21, "BAC": 40, "GS": -2, "XLF": -33})
    algo.open_pairs[("EWA", "EWC")] = ps.OpenPair("EWA", "EWC", "short_a", 20, 21, now)
    assert sorted(flattened(broker, algo)) == [
        ("BAC", "SELL", 40, outside),
        ("EWA", "BUY", 20, outside),
        ("EWC", "SELL", 21, outside),
        ("GS", "BUY", 2, outside),
        ("XLF", "BUY", 33, outside),
    ]
    assert broker.positions == {} and algo.open_pairs == {}
