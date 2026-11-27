"""Lee-Ready trade classification, windowed flow stats, and time-of-day
relative volume (pure functions behind /market/flow and /market/rvol)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.core.order_flow import Quote, Trade, classify_trades, flow_stats, relative_volume

T0 = datetime(2026, 10, 30, 14, 0, 0, tzinfo=UTC)


def at(s: float) -> datetime:
    return T0 + timedelta(seconds=s)


def test_quote_rule_then_tick_test():
    quotes = [Quote(at(0), 100.00, 100.10)]
    trades = [
        Trade(at(0.5), 100.10, 100),  # at the ask -> buy
        Trade(at(0.6), 100.00, 100),  # at the bid -> sell
        Trade(at(0.7), 100.07, 100),  # above mid -> buy
        Trade(at(0.8), 100.03, 100),  # below mid -> sell
        Trade(at(0.9), 100.05, 100),  # at mid -> tick test: up from 100.03 -> buy
        Trade(at(5.0), 100.04, 100),  # quote stale (>2s) -> tick test: down -> sell
        Trade(at(5.1), 100.04, 100),  # zero tick -> same as previous -> sell
    ]
    sides = [(side, by_quote) for _, side, by_quote in classify_trades(trades, quotes)]
    assert sides == [
        (1, True),
        (-1, True),
        (1, True),
        (-1, True),
        (1, False),
        (-1, False),
        (-1, False),
    ]


def test_flow_stats_window_and_ratio():
    quotes = [Quote(at(0), 50.0, 50.02)]
    trades = [Trade(at(i * 0.1), 50.02, 10) for i in range(15)]  # 15 buys @ ask
    trades += [Trade(at(1.5 + i * 0.1), 50.0, 10) for i in range(5)]  # 5 sells @ bid
    trades.append(Trade(at(-120), 50.02, 1000))  # before the window: ignored
    stats = flow_stats(trades, quotes, end=at(3), seconds=60)
    assert stats["trades"] == 20 and stats["volume"] == 200
    assert (stats["buy_volume"], stats["sell_volume"]) == (150, 50)
    assert stats["buy_ratio"] == 0.75 and stats["quote_rule_share"] == 1.0
    assert stats["span_s"] == 1.9 and stats["last_price"] == 50.0
    empty = flow_stats([], [], end=at(0), seconds=60)
    assert empty["trades"] == 0 and empty["buy_ratio"] is None


def _bars(day: str, minutes: int, volume: float) -> list:
    ny = ZoneInfo("America/New_York")
    start = datetime.fromisoformat(f"{day}T09:30:00").replace(tzinfo=ny)
    return [
        SimpleNamespace(date=start + timedelta(minutes=m), volume=volume) for m in range(minutes)
    ]


def test_relative_volume_compares_same_time_of_day():
    # Prior sessions: 390 min x 100 sh; today: 60 min in, 300 sh/min.
    bars = (
        _bars("2026-10-27", 390, 100) + _bars("2026-10-28", 390, 100) + _bars("2026-10-29", 60, 300)
    )
    rv = relative_volume(bars)
    # Today 18,000 vs 6,000 by 10:29 on prior days -> 3x (not 18,000/39,000).
    assert rv["rvol"] == 3.0 and rv["days"] == 2
    assert rv["today_volume"] == 18000 and rv["avg_volume_to_time"] == 6000
    assert relative_volume(_bars("2026-10-29", 60, 300)) is None  # no prior session


def test_order_flow_can_end_at_a_past_moment(monkeypatch):
    """Research on past entries: ``end`` (New York time) asks IB for the ticks
    before that moment and ends the window there, not at now."""
    import asyncio

    from app.services import market_service as ms

    ny = ZoneInfo("America/New_York")
    at = datetime(2026, 11, 25, 10, 5, 8, tzinfo=ny).astimezone(UTC)
    asked = []

    def ticks(contract, start, end, n, what, useRth):
        asked.append((end, what))
        attrib = SimpleNamespace(unreported=False)
        if what == "TRADES":
            rows = [
                SimpleNamespace(
                    time=at - timedelta(seconds=s), price=10.02, size=100, tickAttribLast=attrib
                )
                for s in (30, 10)
            ]
        else:
            rows = [
                SimpleNamespace(time=at - timedelta(seconds=s), priceBid=10.0, priceAsk=10.02)
                for s in (31, 11)
            ]

        async def done():
            return rows

        return done()

    async def stock(symbol):
        return SimpleNamespace(symbol=symbol)

    async def passthrough(coro, what, timeout=None):
        return await coro

    monkeypatch.setattr(ms.contracts, "stock", stock)
    monkeypatch.setattr(
        ms.ib_connection, "get_ib", lambda: SimpleNamespace(reqHistoricalTicksAsync=ticks)
    )
    monkeypatch.setattr(ms, "ib_request", passthrough)
    service = ms.MarketService()
    out = asyncio.run(service.get_order_flow("ANT", 60, end="2026-11-25T10:05:08"))
    assert {e for e, _ in asked} == {at}
    assert out["window_end"] == at.isoformat() and out["buy_ratio"] == 1.0 and out["trades"] == 2
    assert out["last_trade_age_s"] == 10.0
    with __import__("pytest").raises(ms.BadRequestError):
        ms._flow_end("yesterday")
