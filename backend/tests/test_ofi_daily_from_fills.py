"""Order flow imbalance keeps its daily loss limit and trade cap across a restart: both are read
from today's own fills at startup (before fees, as the running total counts them)."""

import asyncio
from datetime import datetime

import order_flow_imbalance_algo as ofi

from app.core.market_calendar import NY

NOW = datetime(2026, 12, 7, 11, 0, tzinfo=NY)
REF = "algo:order_flow_imbalance"


def fill(side, shares, price, hms, perm, symbol="SPY", ref=REF, day="2026-12-07"):
    return {
        "time": datetime.fromisoformat(f"{day}T{hms}-05:00").isoformat(),
        "symbol": symbol,
        "side": side,
        "shares": shares,
        "price": price,
        "permId": perm,
        "orderRef": ref,
        "commission": 1.0,
        "realizedPNL": None,
    }


FILLS = [
    fill("BOT", 10, 100.00, "10:00:00", 1),
    fill("SLD", 4, 99.90, "10:01:00", 2),  # a partial stop fill
    fill("SLD", 6, 99.80, "10:01:05", 3),
    fill("BOT", 5, 101.00, "10:30:00", 4),
    fill("BOT", 5, 101.00, "10:30:00", 4),  # the same order's second fill: one scalp
    fill("SLD", 10, 101.10, "10:31:00", 5),
    fill("BOT", 100, 50.0, "10:40:00", 9, ref="algo:vwap_reversion"),  # another algo's
    fill("SLD", 100, 40.0, "10:41:00", 10, ref="manual:dashboard"),
    fill("BOT", 10, 90.0, "15:00:00", 11, day="2026-12-04"),  # an earlier day
    fill("SLD", 3, 98.0, "11:00:00", 12, symbol="QQQ"),  # no buy of it today: not counted
]


def test_day_from_fills_is_fifo_before_fees_and_counts_buy_orders():
    pnl, scalps = ofi.day_from_fills(FILLS, NOW)
    want = 4 * (99.90 - 100.00) + 6 * (99.80 - 100.00) + 10 * (101.10 - 101.00)
    assert round(pnl, 6) == round(want, 6)  # -0.6 before fees; fees are not taken off
    assert scalps == 2


class FakeBackend:
    def __init__(self, execs):
        self.execs = execs

    async def executions(self):
        return self.execs


def test_a_restart_keeps_the_loss_limit_and_the_trade_cap(monkeypatch):
    monkeypatch.setattr(ofi, "now_ny", lambda: NOW)
    losing = [fill("BOT", 100, 100.0, "10:00:00", 1), fill("SLD", 100, 99.40, "10:00:30", 2)]
    algo = ofi.OrderFlowImbalanceAlgo()
    algo.backend = FakeBackend(losing)
    asyncio.run(algo._load_day())
    assert round(algo.daily_pnl, 6) == -60.0 and algo.trades_today == 1
    assert algo.daily_pnl <= ofi.DAILY_LOSS_LIMIT  # the entry gate stays shut after the restart
    algo._reset_day_if_needed()  # same day: nothing reset
    assert round(algo.daily_pnl, 6) == -60.0

    fresh = ofi.OrderFlowImbalanceAlgo()
    fresh.backend = FakeBackend(None)  # fills unreadable: start from 0, as before
    asyncio.run(fresh._load_day())
    assert (fresh.daily_pnl, fresh.trades_today) == (0.0, 0)


def test_sells_match_the_oldest_buys_first():
    fills = [
        fill("BOT", 10, 100.0, "10:00:00", 1),
        fill("BOT", 10, 102.0, "10:00:10", 2),  # a second entry before the first was sold
        fill("SLD", 15, 101.0, "10:01:00", 3),
    ]
    pnl, scalps = ofi.day_from_fills(fills, NOW)
    assert round(pnl, 6) == 10 * (101 - 100) + 5 * (101 - 102)  # +5; LIFO would give -5
    assert scalps == 2


def test_run_loads_the_day_before_anything_else(monkeypatch):
    monkeypatch.setattr(ofi, "now_ny", lambda: NOW)
    order = []

    class Backend(FakeBackend):
        async def executions(self):
            order.append("fills")
            return [fill("BOT", 100, 100.0, "10:00:00", 1), fill("SLD", 100, 99.0, "10:00:30", 2)]

        async def owned_positions_answered(self):
            order.append("positions")
            return {}

    algo = ofi.OrderFlowImbalanceAlgo()
    algo.backend = Backend(None)

    async def one_cycle():
        algo._running = False

    monkeypatch.setattr(algo, "_cycle", one_cycle)
    monkeypatch.setattr(ofi, "POLL_SECONDS", 0)
    asyncio.run(algo.run())
    assert order == ["fills", "positions"] and round(algo.daily_pnl, 6) == -100.0
