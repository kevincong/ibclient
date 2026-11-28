"""ttr's fill log line names the real start of the broker trail (what the exit replay reads)."""

import asyncio
import re

from tests.test_algos import FAKE_NOW


def test_fill_log_prints_the_break_even_start_not_the_entry_limit(broker, monkeypatch):
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(tt, "NATIVE_EXITS", True)
    lines: list[str] = []
    monkeypatch.setattr(tt, "log", lines.append)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    broker.quotes["ABC"] = {
        "symbol": "ABC", "bid": 49.99, "ask": 50.0, "last": 50.0, "spread_pct": 0.0002,
    }  # fmt: skip

    async def run():
        assert await algo._open_position("ABC", 10, 50.0, 0.02)
        await algo.backend.aclose()

    asyncio.run(run())
    stop = broker.orders_of("stop")[-1]
    limit = round(50.0 * (1 + tt.QUOTE_BUFFER_PCT), 2)
    start = stop["stop_adjust_stop_price"]
    assert start != limit  # costs put break-even above the entry limit
    (fill,) = [x for x in lines if "broker exits" in x]
    m = re.search(r"stop -> trail from ([\d.]+) at ([\d.]+)", fill)
    assert m and float(m.group(1)) == start
    assert float(m.group(2)) == stop["stop_adjust_trigger_price"]
