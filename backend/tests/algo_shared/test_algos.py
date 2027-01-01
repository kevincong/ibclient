"""Strategy-level tests for the trading algos against the mocked backend.

Each test drives an algo's real ``_cycle``/monitor code over MockBroker and
asserts on the orders it placed and the state it kept — entries, protective
stops, ratchets, graduations, gates, and exit accounting.
"""

import asyncio
import contextlib
import json
import math
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.core.orders.costs import commission
from conftest import bars_for


def _covers_costs(stop: float, entry: float, side: int, shares: int) -> bool:
    """A stop-out there nets >= 0 after both commissions (break-even means
    after all costs, never the raw entry)."""
    return side * (stop - entry) * shares >= 2 * commission(shares, entry) - 1e-9


NY = ZoneInfo("America/New_York")
FAKE_NOW = datetime(2026, 7, 2, 10, 0, 0, tzinfo=NY)  # Thursday 10:00 ET
DAY = "2026-07-02"


def test_orb_full_lifecycle(broker, monkeypatch):
    """Range build -> volume-confirmed breakout -> risk sizing -> stop at range
    mid -> +1R breakeven ratchet -> +2R trailing graduation -> exit accounting."""
    import opening_range_breakout_algo as orb

    monkeypatch.setattr(orb, "now_ny", lambda: FAKE_NOW)

    # Opening range 9:30-9:44: 100-101 @ 1000 sh/bar, then a 2500-sh breakout bar.
    specs = [(9, 30 + i, 100.5, 101.0, 100.0, 100.5, 1000) for i in range(15)]
    specs += [(9, 45 + i, 100.8, 101.0, 100.6, 100.9, 900) for i in range(14)]
    specs += [(9, 59, 101.0, 101.4, 101.0, 101.3, 2500)]
    broker.history["TSLA"] = bars_for(DAY, specs)
    broker.quotes["TSLA"] = {
        "symbol": "TSLA",
        "bid": 101.28,
        "ask": 101.32,
        "last": 101.30,
        "spread_pct": 0.0004,
    }
    for s in orb.SYMBOLS:
        broker.history.setdefault(s, [])  # no bars -> no range -> skipped

    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()

    async def run():
        # Entry
        await algo._cycle()
        assert "TSLA" in algo.active, "breakout entry did not trigger"
        pos = algo.active["TSLA"]
        limit = round(101.32 * (1 + orb.QUOTE_BUFFER_PCT), 2)  # priced off the ask
        assert pos.entry_price == limit
        expected_shares = min(
            int(orb.RISK_PER_TRADE / (limit - 100.5)), int(orb.MAX_NOTIONAL / limit)
        )
        assert pos.shares == expected_shares
        assert pos.stop_price == 100.5  # range midpoint
        assert broker.orders_of("stop")[-1]["stop_price"] == 100.5

        # +1R -> breakeven ratchet
        r = pos.r_per_share
        broker.positions["TSLA"]["marketPrice"] = pos.entry_price + 1.05 * r
        await algo._cycle()
        assert pos.breakeven_moved
        assert broker.cancelled, "old stop was not cancelled"
        be = broker.orders_of("stop")[-1]["stop_price"]
        assert be == pos.breakeven_price and _covers_costs(be, pos.entry_price, 1, pos.shares)

        # +2R -> trailing graduation
        broker.positions["TSLA"]["marketPrice"] = pos.entry_price + 2.1 * r
        await algo._cycle()
        assert pos.trailing_placed
        assert broker.orders_of("trailing-stop")

        # Position disappears (trail hit) -> exit accounting + one-shot burned
        exit_px = pos.entry_price + 1.8 * r
        pos.last_market_price = exit_px
        pos.entry_time = FAKE_NOW - timedelta(minutes=5)
        broker.positions.pop("TSLA")
        await algo._cycle()
        assert "TSLA" not in algo.active
        assert abs(algo._estimated_pnl - (exit_px - pos.entry_price) * pos.shares) < 1e-6
        # No fills reported yet: the limit reads the lower figure, 0, not the estimated win.
        assert algo.daily_pnl == 0.0
        assert "TSLA" in algo.traded_today
        await algo.backend.aclose()

    asyncio.run(run())


def test_orb_reads_the_quote_before_each_end_of_day_close(broker, monkeypatch):
    """The backend stamps an order's arrival quote only from a line already streaming, so the
    15:55 close goes out right after a quote read (execq measures the exit's crossing cost);
    a failed read never holds the close up."""
    import opening_range_breakout_algo as orb

    now = [FAKE_NOW]
    monkeypatch.setattr(orb, "now_ny", lambda: now[0])
    specs = [(9, 30 + i, 100.5, 101.0, 100.0, 100.5, 1000) for i in range(15)]
    specs += [(9, 45 + i, 100.8, 101.0, 100.6, 100.9, 900) for i in range(14)]
    specs += [(9, 59, 101.0, 101.4, 101.0, 101.3, 2500)]
    for sym in ("TSLA", "NVDA"):
        broker.history[sym] = bars_for(DAY, specs)
        broker.quotes[sym] = {
            "symbol": sym, "bid": 101.28, "ask": 101.32, "last": 101.30, "spread_pct": 0.0004,
        }  # fmt: skip
    for s in orb.SYMBOLS:
        broker.history.setdefault(s, [])
    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()

    async def run():
        await algo._cycle()
        assert {"TSLA", "NVDA"} <= set(algo.active)
        broker.quotes.pop("NVDA")  # its quote now fails
        now[0] = FAKE_NOW.replace(hour=15, minute=56)
        broker.requests.clear()
        await algo._cycle()
        assert "TSLA" not in broker.positions and "NVDA" not in broker.positions
        paths = [r.url.path for r in broker.requests]
        for sym in ("TSLA", "NVDA"):
            assert f"/market/quote/{sym}" in paths[: paths.index(f"/positions/close/{sym}")]
        await algo.backend.aclose()

    asyncio.run(run())


def test_orb_puts_a_stop_back_when_its_1555_close_fails(broker, monkeypatch):
    """The cycle stops at 16:00: a 15:55 close that kept failing left the position overnight with
    its stop cancelled. A failed close re-arms the stop (the break-even one once ratcheted); a stop
    still working is taken over, never doubled, and one being cancelled isn't taken for one."""
    import opening_range_breakout_algo as orb

    monkeypatch.setattr(orb, "now_ny", lambda: FAKE_NOW.replace(hour=15, minute=56))
    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()
    broker.close_status["TSLA"] = 503
    broker.close_status["NVDA"] = 503
    broker.positions = {
        s: {"symbol": s, "position": 10, "avgCost": 100.0, "marketPrice": 101.0}
        for s in ("TSLA", "NVDA")
    }
    for s in ("TSLA", "NVDA"):
        algo.backend.ledger.add(s, 10)
        algo.active[s] = orb.ActivePosition(
            symbol=s, shares=10, entry_price=100.0, stop_price=99.0, entry_time=FAKE_NOW,
            hard_stop_id=7 if s == "TSLA" else 8,
        )  # fmt: skip
    algo.active["NVDA"].breakeven_moved, algo.active["NVDA"].breakeven_price = True, 100.2
    broker.open_orders = [
        {"orderId": 7, "symbol": "TSLA", "action": "SELL", "orderType": "STP", "auxPrice": 99.0,
         "orderRef": orb.ORDER_REF, "status": "PendingCancel", "secType": "STK"},
    ]  # fmt: skip

    async def run():
        await algo._flatten_all()
        stops = {o["symbol"]: o for o in broker.orders if o["_kind"] == "stop"}
        assert set(stops) == {"TSLA", "NVDA"}
        assert stops["TSLA"]["stop_price"] == 99.0 and stops["NVDA"]["stop_price"] == 100.2
        assert {"TSLA", "NVDA"} <= set(algo.active)
        assert algo.active["TSLA"].hard_stop_id not in (None, 7)

        broker.orders.clear()  # the next try: NVDA's re-armed stop shows as working
        nvda_stop = algo.active["NVDA"].hard_stop_id
        broker.open_orders = [
            {"orderId": nvda_stop, "symbol": "NVDA", "action": "SELL", "orderType": "STP",
             "auxPrice": 100.2, "orderRef": orb.ORDER_REF, "status": "Submitted", "secType": "STK"},
        ]  # fmt: skip
        monkeypatch.setattr(algo.backend, "cancel", _no_cancel)
        await algo._flatten_all()
        assert [o["symbol"] for o in broker.orders if o["_kind"] == "stop"] == ["TSLA"]
        assert algo.active["NVDA"].hard_stop_id == nvda_stop

        broker.orders.clear()  # open orders unreadable: no stop placed, the position kept
        broker.open_orders_fail = True
        await algo._flatten_all()
        assert [o for o in broker.orders if o["_kind"] == "stop"] == []
        assert {"TSLA", "NVDA"} <= set(algo.active)
        await algo.backend.aclose()

    asyncio.run(run())


async def _no_cancel(order_id):  # the cancel hasn't reached the listing yet
    return None


def test_orb_loss_limit_reads_the_fills_and_survives_a_restart(broker, monkeypatch):
    """11-23: a stop filled at 347.56 with $2.03 fees lost $12.71, but the
    estimate from the last position price (348.07, no fees) said -$8.65. The
    limit reads the fills, also after a restart, and counts no other algo's."""
    import opening_range_breakout_algo as orb

    monkeypatch.setattr(orb, "now_ny", lambda: FAKE_NOW.replace(hour=10, minute=30))
    for s in orb.SYMBOLS:
        broker.history.setdefault(s, [])
    when = _utc(FAKE_NOW.replace(hour=10))
    broker.executions = [
        {"symbol": "AAPL", "orderRef": "algo:orb", "realizedPNL": 0.0, "time": when},
        {"symbol": "AAPL", "orderRef": "algo:orb", "realizedPNL": -12.708663, "time": when},
        {"symbol": "BA", "orderRef": "algo:top_trade_rate", "realizedPNL": -50.0, "time": when},
    ]
    algo = orb.OpeningRangeBreakoutAlgo()  # a fresh run: nothing estimated
    algo.backend.http = broker.client()

    async def run():
        await algo._cycle()
        assert algo.daily_pnl == pytest.approx(-12.708663)
        # A loss past the limit blocks new entries until tomorrow.
        broker.executions.append(
            {"symbol": "AAPL", "orderRef": "algo:orb", "realizedPNL": -30.0, "time": when}
        )
        algo._pnl_stale = True  # as after an exit
        await algo._cycle()
        assert algo.daily_pnl <= orb.DAILY_LOSS_LIMIT
        await algo.backend.aclose()

    asyncio.run(run())


def test_exit_fill_is_the_closing_fills_average():
    """The fills that closed the position: its own and untagged (by hand) ones on the exit side
    after it opened, weighted by shares; never another algo's; None until every share is there."""
    from utils import fills

    since = FAKE_NOW.replace(hour=10)
    at = lambda m: _utc(FAKE_NOW.replace(hour=10, minute=m))  # noqa: E731
    execs = [
        {"symbol": "AMD", "side": "SLD", "shares": 1.0, "price": 400.0, "orderRef": "algo:orb", "time": _utc(FAKE_NOW.replace(hour=9, minute=50))},  # before it opened
        {"symbol": "AMD", "side": "SLD", "shares": 2.0, "price": 99.0, "orderRef": "algo:top_trade_rate", "time": at(5)},
        {"symbol": "AMD", "side": "BOT", "shares": 3.0, "price": 100.0, "orderRef": "algo:orb", "time": at(1)},
        {"symbol": "AMD", "side": "SLD", "shares": 2.0, "price": 101.0, "orderRef": "algo:orb", "time": at(10)},
        {"symbol": "AMD", "side": "SLD", "shares": 1.0, "price": 104.0, "orderRef": "", "time": at(11)},
    ]  # fmt: skip
    assert fills.exit_fill(execs, "AMD", "algo:orb", "SLD", 3, since) == pytest.approx(102.0)
    assert fills.exit_fill(execs[:4], "AMD", "algo:orb", "SLD", 3, since) is None  # 1 share short


def test_read_exit_fill_waits_for_late_fills_but_not_for_an_unreachable_backend():
    from utils import fills

    since = datetime(2026, 12, 8, 10, 0, tzinfo=NY)
    row = {"symbol": "AMD", "side": "SLD", "shares": 3.0, "price": 101.0, "orderRef": "algo:orb", "time": "2026-12-08T20:55:01+00:00"}  # fmt: skip

    def reader(answers):
        calls = []

        async def executions():
            calls.append(1)
            return answers[min(len(calls), len(answers)) - 1]

        return executions, calls

    late, late_calls = reader([[], [], [row]])
    assert asyncio.run(fills.read_exit_fill(late, "AMD", "algo:orb", "SLD", 3, since)) == 101.0
    assert len(late_calls) == 3
    down, down_calls = reader([None])
    assert asyncio.run(fills.read_exit_fill(down, "AMD", "algo:orb", "SLD", 3, since)) is None
    assert len(down_calls) == 1  # unreachable: no waiting


def test_orb_logs_its_exit_at_the_fills(broker, monkeypatch):
    """12-03: a break-even stop filled at 482.61 while the last position price seen was 484.36;
    the exit line (read by pnl_check) carries the fill, the estimate only without fills."""
    import opening_range_breakout_algo as orb

    monkeypatch.setattr(orb, "now_ny", lambda: FAKE_NOW.replace(hour=13, minute=40))
    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()
    lines = []
    monkeypatch.setattr(orb, "log", lines.append)
    entry = FAKE_NOW.replace(hour=10, minute=0)

    def pos():
        return orb.ActivePosition(
            symbol="AMD",
            shares=1,
            entry_price=480.44,
            stop_price=470.0,
            entry_time=entry,
            last_market_price=484.36,
        )

    broker.executions = [
        {"symbol": "AMD", "side": "SLD", "shares": 1.0, "price": 482.61, "orderRef": "algo:orb", "time": _utc(FAKE_NOW.replace(hour=13, minute=37))}
    ]  # fmt: skip

    async def run():
        await algo._handle_exit("AMD", pos())
        assert "exited @ 482.61 (fills) realized=+2.17" in lines[-1]
        broker.executions = []
        await algo._handle_exit("AMD", pos())
        assert "exited ~@ 484.36 est. realized=+3.92" in lines[-1]
        await algo.backend.aclose()

    asyncio.run(run())


def test_orb_logs_a_1555_close_at_its_fills_reported_after_the_close(broker, monkeypatch):
    """12-08: ADBE's 15:55 close was logged at 219.83, the last price seen, while it filled at
    220.30; the line now waits for the fills IB reports a moment after the close."""
    import opening_range_breakout_algo as orb

    from utils import fills

    monkeypatch.setattr(orb, "now_ny", lambda: FAKE_NOW.replace(hour=15, minute=55))
    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()
    lines = []
    monkeypatch.setattr(orb, "log", lines.append)
    algo.active["ADBE"] = orb.ActivePosition(
        symbol="ADBE",
        shares=2,
        entry_price=221.0,
        stop_price=215.0,
        entry_time=FAKE_NOW.replace(hour=10, minute=0),
        last_market_price=219.83,
    )
    broker.positions["ADBE"] = {"symbol": "ADBE", "position": 2, "avgCost": 221.0}
    broker.close_execs["ADBE"] = [
        {"symbol": "ADBE", "side": "SLD", "shares": 2.0, "price": 219.70, "orderRef": "algo:orb", "time": _utc(FAKE_NOW.replace(hour=15, minute=55, second=1))}
    ]  # fmt: skip

    async def run():
        await algo._flatten_all()
        assert "[ADBE] exited @ 219.70 (fills) realized=-2.60" in lines[-1]
        # No fills at all (e.g. a close IB hasn't filled): the estimate after the last read.
        reads = sum(r.url.path == "/orders/executions" for r in broker.requests)
        broker.executions = []
        broker.requests.clear()
        price = await fills.read_exit_fill(
            algo.backend.executions, "ADBE", "algo:orb", "SLD", 2, FAKE_NOW
        )
        assert price is None
        assert (
            sum(r.url.path == "/orders/executions" for r in broker.requests)
            == fills.EXIT_FILL_READS
        )
        assert reads >= 2  # the first read after the close didn't have the fill yet
        await algo.backend.aclose()

    asyncio.run(run())


def test_vwap_reversion_logs_a_stop_exit_at_the_fills(broker, monkeypatch):
    """12-07: DIA's broker stop filled at 506.54 while the last position price seen was 506.91; the exit
    line (read by pnl_check) carries the fill, the estimate only without fills."""
    import vwap_reversion_algo as vr

    monkeypatch.setattr(vr, "now_ny", lambda: FAKE_NOW.replace(hour=13, minute=40))
    algo = vr.VwapReversionAlgo()
    algo.backend.http = broker.client()
    lines = []
    monkeypatch.setattr(vr, "log", lines.append)
    entry = FAKE_NOW.replace(hour=13, minute=0)

    def held():
        algo.active["DIA"] = vr.ActivePosition(
            symbol="DIA", side=1, shares=1, entry_price=507.39, stop_price=506.58,
            entry_time=entry, last_market_price=506.91,
        )  # fmt: skip

    broker.executions = [
        {"symbol": "DIA", "side": "SLD", "shares": 1.0, "price": 506.54, "orderRef": "algo:vwap_reversion", "time": _utc(FAKE_NOW.replace(hour=13, minute=15))}
    ]  # fmt: skip

    async def run():
        held()
        await algo._monitor({})  # the broker says flat: the stop took it out
        assert "[DIA] exited @ 506.54 (fills) realized=-0.85 (stop)" in lines[-1]
        broker.executions = []
        held()
        await algo._monitor({})
        assert "[DIA] exited ~@ 506.91 est. realized=-0.48 (stop)" in lines[-1]
        await algo.backend.aclose()

    asyncio.run(run())


def test_soxl_logs_its_exit_net_from_the_fills(broker, monkeypatch):
    """12-07: SOXS bought 18 @ 52.77 (commission 1.00), sold @ 53.11 (1.02): IB's realized P&L on the
    closing fill is +4.10. The old line, from the position's average cost (52.8256: IB books the entry
    commission into it), read +5.12, $1 under gross. A disaster stop's exit is logged too."""
    import soxl_soxs_momentum_algo as sx

    monkeypatch.setattr(sx, "now_ny", lambda: FAKE_NOW.replace(hour=11))
    monkeypatch.setattr(sx, "EXIT_PNL_READS", 1)
    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()
    algo._entry_time = FAKE_NOW.replace(hour=9, minute=30)
    lines = []
    monkeypatch.setattr(sx, "log", lines.append)
    held = sx.Holding("SOXS", 18, 52.77 + 1.000054 / 18)
    sold = {"symbol": "SOXS", "side": "SLD", "shares": 18.0, "price": 53.11, "orderRef": "algo:soxl_soxs", "time": _utc(FAKE_NOW.replace(hour=10, minute=1))}  # fmt: skip

    async def run():
        broker.executions = [sold | {"realizedPNL": 4.100199}]
        await algo._log_exit(held, 53.11, "regime-flip")
        assert lines[-1] == "[SOXS] exited @ 53.11 pnl=+4.10 net (regime-flip)"
        await algo._log_exit(held, None, "disaster stop")  # no price of its own: the fill's
        assert lines[-1] == "[SOXS] exited @ 53.11 pnl=+4.10 net (disaster stop)"
        broker.executions = [sold]  # the commission report (and realizedPNL) not in yet
        await algo._log_exit(held, 53.11, "regime-flip")
        assert lines[-1] == "[SOXS] exited @ 53.11 pnl=+5.12 est. (regime-flip)"
        broker.executions = [sold | {"realizedPNL": 4.100199}]
        lines.clear()

        async def stop_filled():
            return "filled"

        async def flat():
            return None

        monkeypatch.setattr(algo, "_cancel_disaster_stop", stop_filled)
        monkeypatch.setattr(algo, "_current_holding", flat)
        assert await algo._exit(held, "regime-flip", "RTH") is True
        assert lines[-1] == "[SOXS] exited @ 53.11 pnl=+4.10 net (disaster stop)"
        await algo.backend.aclose()

    asyncio.run(run())


def test_soxl_waits_briefly_for_a_closing_fills_report(broker, monkeypatch):
    import soxl_soxs_momentum_algo as sx

    monkeypatch.setattr(sx, "now_ny", lambda: FAKE_NOW.replace(hour=11))
    algo = sx.SoxlSoxsMomentumAlgo()
    algo._entry_time = FAKE_NOW.replace(hour=9, minute=30)
    lines, reads = [], []
    monkeypatch.setattr(sx, "log", lines.append)
    sold = {"symbol": "SOXS", "side": "SLD", "shares": 18.0, "price": 53.11, "orderRef": "algo:soxl_soxs", "time": _utc(FAKE_NOW.replace(hour=10, minute=1))}  # fmt: skip

    async def executions():
        reads.append(1)  # the commission report lands after the first read
        return [sold] if len(reads) == 1 else [sold | {"realizedPNL": 4.100199}]

    async def no_wait(_):
        return None

    monkeypatch.setattr(algo.backend, "executions", executions)
    monkeypatch.setattr(sx.asyncio, "sleep", no_wait)
    asyncio.run(algo._log_exit(sx.Holding("SOXS", 18, 52.8256), 53.11, "regime-flip"))
    assert lines[-1] == "[SOXS] exited @ 53.11 pnl=+4.10 net (regime-flip)" and len(reads) == 2


def test_exit_realized_needs_every_closing_fills_report():
    from utils import fills

    since = FAKE_NOW
    t = _utc(FAKE_NOW.replace(hour=11))
    execs = [
        {"symbol": "SOXL", "side": "SLD", "shares": 10.0, "price": 33.0, "orderRef": "algo:soxl_soxs", "time": t, "realizedPNL": 2.5},
        {"symbol": "SOXL", "side": "SLD", "shares": 20.0, "price": 33.0, "orderRef": "algo:soxl_soxs", "time": t, "realizedPNL": 5.0},
        {"symbol": "SOXL", "side": "SLD", "shares": 5.0, "price": 33.0, "orderRef": "algo:other", "time": t, "realizedPNL": 99.0},
    ]  # fmt: skip
    assert fills.exit_realized(execs, "SOXL", "algo:soxl_soxs", "SLD", 30, since) == pytest.approx(
        7.5
    )
    assert fills.exit_realized(execs[:1], "SOXL", "algo:soxl_soxs", "SLD", 30, since) is None
    execs[1] = {k: v for k, v in execs[1].items() if k != "realizedPNL"}
    assert fills.exit_realized(execs, "SOXL", "algo:soxl_soxs", "SLD", 30, since) is None


def _old_soxl_rule(sx, monkeypatch):
    """SOXL_RULE=momentum, the rule until 2026-12-28 (the new one: test_soxl_after_fall.py)."""
    monkeypatch.setattr(sx, "RULE", "momentum")
    monkeypatch.setattr(sx, "STOP_LOSS_PCT", 0.03)


def test_soxl_hysteresis_gates_and_min_hold(broker, monkeypatch):
    """Hysteresis (strong ROC to enter, weaker to stay), the entry spread gate,
    ask-priced buys, and the minimum-hold deferral of regime flips."""
    import soxl_soxs_momentum_algo as sx

    _old_soxl_rule(sx, monkeypatch)
    monkeypatch.setattr(sx, "now_ny", lambda: FAKE_NOW)

    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()

    def set_closes(closes):
        broker.history["SOXL"] = [
            {
                "date": str(FAKE_NOW - timedelta(minutes=len(closes) - 1 - i)),
                "open": c,
                "high": c,
                "low": c,
                "close": c,
                "volume": 100,
            }
            for i, c in enumerate(closes)
        ]

    base = [100 + 0.05 * i for i in range(30)]

    async def run():
        # A ~1.3% move no longer opens a regime; a 2% one does.
        set_closes(base + [101.5 + 0.25 * i for i in range(6)])
        assert await algo._signal(None) == "NEUTRAL"
        # Strong uptrend enters; a plateau is too weak to enter but keeps a held BULL.
        set_closes(base + [101.5 + 0.4 * i for i in range(6)])
        assert await algo._signal(None) == "BULL"
        set_closes(base + [101.5] * 6)
        assert await algo._signal(None) == "NEUTRAL"
        assert await algo._signal("SOXL") == "BULL"

        # Wide book blocks the entry; tight book buys at ask * (1 + buffer).
        broker.quotes["SOXL"] = {
            "symbol": "SOXL",
            "bid": 20.00,
            "ask": 20.30,
            "last": 20.15,
            "spread_pct": 0.0149,
        }
        await algo._enter("SOXL", "RTH")
        assert not broker.orders_of("limit"), "spread gate failed to block entry"

        broker.quotes["SOXL"] = {
            "symbol": "SOXL",
            "bid": 20.10,
            "ask": 20.12,
            "last": 20.11,
            "spread_pct": 0.001,
        }
        await algo._enter("SOXL", "RTH")
        buys = broker.orders_of("limit", action="BUY")
        assert buys[-1]["limit_price"] == round(20.12 * (1 + sx.QUOTE_BUFFER_PCT), 2)
        assert algo._entry_time is not None

        # A confirmed regime->flat signal is deferred while under the min hold.
        set_closes([*base, 101.5, 101.4, 101.2, 101.1, 101.0, 100.9])
        assert await algo._signal("SOXL") in ("NEUTRAL", "BEAR")
        algo._pending_target = None
        algo._pending_count = 0
        broker.orders.clear()
        for _ in range(sx.SIGNAL_CONFIRM_CYCLES):
            await algo._cycle()
        assert not broker.orders_of("limit", action="SELL"), (
            "min-hold failed to defer the regime flip"
        )
        await algo.backend.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("bars", "age_min", "stale"),
    [
        (0, 0, True),  # a failed read: [] (2026-11-24: sold a position in an IB outage)
        (27, 0, True),  # 04:00-04:26: too few bars yet
        (40, 6, True),  # overnight: IB has no bars, so the last one is from 19:59
        (40, 4, False),
    ],
)
def test_soxl_missing_or_old_bars_are_not_a_signal(broker, monkeypatch, bars, age_min, stale):
    """Unknown holds: no entry, no regime exit. The stop still works."""
    import soxl_soxs_momentum_algo as sx

    _old_soxl_rule(sx, monkeypatch)
    clock = [FAKE_NOW]
    monkeypatch.setattr(sx, "now_ny", lambda: clock[0])
    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()
    good = [100.0] * 40  # flat prices: a real NEUTRAL, which exits
    broker.history["SOXL"] = [
        {"date": str(FAKE_NOW - timedelta(minutes=age_min + bars - 1 - i)), "close": c}
        for i, c in enumerate(good[:bars])
    ]
    quote = {"symbol": "SOXL", "bid": 30.0, "ask": 30.02, "last": 30.01, "spread_pct": 0.0007}
    broker.quotes["SOXL"] = quote

    async def run():
        broker.positions["SOXL"] = {"symbol": "SOXL", "position": 29, "avgCost": 30.0}
        algo.backend.ledger.add("SOXL", 29)
        algo._entry_time = FAKE_NOW - timedelta(hours=1)  # past the minimum hold
        for _ in range(4):
            await algo._cycle()
        assert bool(broker.orders_of("limit", action="SELL")) is not stale
        if stale:
            assert await algo._signal(None) is None
            broker.quotes["SOXL"] = {**quote, "bid": 29.0, "ask": 29.02, "last": 29.01}  # -3.3%
            await algo._cycle()
            assert len(broker.orders_of("limit", action="SELL")) == 1  # the stop
        await algo.backend.aclose()

    asyncio.run(run())


def test_soxl_an_unknown_read_restarts_the_confirmation(broker, monkeypatch):
    """One bad read between two good ones: the flip needs two good ones in a row."""
    import soxl_soxs_momentum_algo as sx

    _old_soxl_rule(sx, monkeypatch)
    monkeypatch.setattr(sx, "now_ny", lambda: FAKE_NOW)
    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()
    broker.positions["SOXL"] = {"symbol": "SOXL", "position": 29, "avgCost": 30.0}
    algo.backend.ledger.add("SOXL", 29)
    algo._entry_time = FAKE_NOW - timedelta(hours=1)
    broker.quotes["SOXL"] = {"symbol": "SOXL", "bid": 30.0, "ask": 30.02, "last": 30.01}
    good = [{"date": str(FAKE_NOW - timedelta(minutes=39 - i)), "close": 100.0} for i in range(40)]

    async def run():
        for bars in (good, [], good):
            broker.history["SOXL"] = bars
            await algo._cycle()
        assert not broker.orders_of("limit", action="SELL")
        await algo._cycle()
        assert broker.orders_of("limit", action="SELL")
        await algo.backend.aclose()

    asyncio.run(run())


@pytest.mark.usefixtures("scale_out")
def test_top_trade_rate_mini_profit_ladder_and_no_time_stop(broker, monkeypatch):
    """Mini-profit protection: at +0.5x stop width, half is sold at the bid and
    the remainder's stop ratchets to breakeven; no time stop; and the
    spread-gated / ask-priced entry path."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder

    # Pin the clock mid-session: at real 15:55-16:00 ET the monitor would be
    # in its end-of-day flatten window and never reach the ratchet logic.
    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)

    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()

    async def run():
        # +0.9% with a 1.5% stop width (default) clears the 0.5x mini-profit
        # trigger: bank half at the bid, breakeven-stop the remainder.
        pos = tt.ActivePosition(
            symbol="ABC",
            shares=7,
            entry_price=100.0,
            entry_time=tt.now_ny() - timedelta(minutes=10),
            last_market_price=100.0,
            hard_stop_id=50,
        )
        algo.active_positions["ABC"] = pos
        broker.positions["ABC"] = {
            "symbol": "ABC",
            "position": 7,
            "avgCost": 100.0,
            "marketPrice": 100.9,
        }
        broker.quotes["ABC"] = {
            "symbol": "ABC",
            "bid": 100.88,
            "ask": 100.92,
            "last": 100.90,
            "spread_pct": 0.0004,
        }
        await algo.monitor_positions()
        assert pos.scaled_out, "mini profit was not banked"
        assert pos.breakeven_moved
        assert pos.shares == 4, "half (3 of 7) should have been sold"
        assert 50 in broker.cancelled
        sells = broker.orders_of("limit", action="SELL")
        assert sells and sells[-1]["quantity"] == 3
        sell_px = round(100.88 * (1 - tt.QUOTE_BUFFER_PCT), 2)
        assert sells[-1]["limit_price"] == sell_px
        assert abs(algo.daily_pnl - (sell_px - 100.0) * 3) < 1e-6, "banked P&L not realized"
        be_stop = broker.orders_of("stop")[-1]
        assert be_stop["quantity"] == 4 and be_stop["stop_price"] == pos.breakeven_level()
        assert _covers_costs(be_stop["stop_price"], 100.0, 1, 4)
        banked = algo.daily_pnl

        # No time stop: 50 min old and barely up, it keeps riding its stop.
        pos2 = tt.ActivePosition(
            symbol="XYZ",
            shares=5,
            entry_price=50.0,
            entry_time=tt.now_ny() - timedelta(minutes=50),
            last_market_price=50.1,
            hard_stop_id=60,
        )
        algo.active_positions["XYZ"] = pos2
        broker.positions["XYZ"] = {
            "symbol": "XYZ",
            "position": 5,
            "avgCost": 50.0,
            "marketPrice": 50.1,
        }
        await algo.monitor_positions()
        assert "XYZ" in algo.active_positions and 60 not in broker.cancelled
        assert algo.daily_pnl == banked

        # Entry: wide spread blocks; tight spread buys at the ask with the
        # vol-scaled stop width recorded on the position.
        broker.quotes["DEF"] = {
            "symbol": "DEF",
            "bid": 10.00,
            "ask": 10.10,
            "last": 10.05,
            "spread_pct": 0.00995,
        }
        await algo._open_position("DEF", 70, 10.05, 0.012)
        assert "DEF" not in algo.active_positions, "spread gate failed"
        broker.quotes["DEF"] = {
            "symbol": "DEF",
            "bid": 10.04,
            "ask": 10.05,
            "last": 10.05,
            "spread_pct": 0.001,
        }
        await algo._open_position("DEF", 70, 10.05, 0.012)
        buys = broker.orders_of("limit", action="BUY")
        assert buys[-1]["limit_price"] == round(10.05 * (1 + tt.QUOTE_BUFFER_PCT), 2)
        def_pos = algo.active_positions["DEF"]
        assert def_pos.stop_pct == 0.012
        entry_stop = broker.orders_of("stop")[-1]
        assert entry_stop["stop_price"] == round(def_pos.entry_price * (1 - 0.012), 2)
        await algo.backend.aclose()

    asyncio.run(run())


def daily_bars(closes) -> list[dict]:
    """Daily bar dicts from a close series (sortable synthetic dates)."""
    return [
        {"date": f"day-{i:04d}", "open": c, "high": c, "low": c, "close": c, "volume": 1000}
        for i, c in enumerate(closes)
    ]


def test_dual_momentum_allocates_then_rotates_defensive(broker, monkeypatch):
    """Relative momentum picks the strongest risk ETF over the T-bill hurdle;
    when every risk asset fails the hurdle, the book rotates to the defensive
    ETF (sell then buy, both as marketable limits)."""
    import etf_dual_momentum_algo as dm

    clock = {"now": FAKE_NOW}
    monkeypatch.setattr(dm, "now_ny", lambda: clock["now"])
    monkeypatch.setattr(dm, "LOOKBACKS", [])  # the classic 12-month score

    n = 220
    # SPY +15% > EFA +8%, both above BIL +4% -> hold SPY.
    broker.history["SPY"] = daily_bars([100 + 15 * i / n for i in range(n)])
    broker.history["EFA"] = daily_bars([100 + 8 * i / n for i in range(n)])
    broker.history["BIL"] = daily_bars([100 + 4 * i / n for i in range(n)])
    broker.quotes["SPY"] = {
        "symbol": "SPY",
        "bid": 500.00,
        "ask": 500.02,
        "last": 500.01,
        "spread_pct": 0.00004,
    }
    broker.quotes["IEF"] = {
        "symbol": "IEF",
        "bid": 95.03,
        "ask": 95.05,
        "last": 95.04,
        "spread_pct": 0.0002,
    }

    algo = dm.EtfDualMomentumAlgo()
    algo.backend.http = broker.client()

    async def run():
        # First allocation happens outside the decision window when flat.
        await algo._cycle()
        assert algo.holding == "SPY"
        buys = broker.orders_of("limit", action="BUY")
        limit = round(500.02 * (1 + dm.QUOTE_BUFFER_PCT), 2)
        assert buys[-1]["symbol"] == "SPY" and buys[-1]["limit_price"] == limit
        assert buys[-1]["quantity"] == int(dm.TARGET_NOTIONAL // limit)
        assert broker.positions["SPY"]["position"] == buys[-1]["quantity"]

        # Same day: the decision is one-shot, no rebalance churn.
        await algo._cycle()
        assert len(broker.orders_of("limit")) == 1

        # 10 more shares bought by hand are not the algo's to sell.
        own = broker.positions["SPY"]["position"]
        broker.positions["SPY"]["position"] = own + 10
        # Regime flip: both risk assets under the hurdle -> defensive (IEF).
        broker.history["SPY"] = daily_bars([100 - 5 * i / n for i in range(n)])
        broker.history["EFA"] = daily_bars([100 - 8 * i / n for i in range(n)])
        clock["now"] = FAKE_NOW.replace(
            day=6, hour=15, minute=45
        )  # next trading day (Jul 3 is a holiday)
        await algo._cycle()
        assert algo.holding == "IEF"
        assert broker.positions["SPY"]["position"] == 10, "sold more or less than its own"
        sells = broker.orders_of("limit", action="SELL")
        assert (sells[-1]["symbol"], sells[-1]["quantity"]) == ("SPY", own)
        assert broker.orders_of("limit", action="BUY")[-1]["symbol"] == "IEF"
        await algo.backend.aclose()

    asyncio.run(run())


def test_dual_momentum_rotation_logs_realized_at_the_fills(broker, monkeypatch):
    """A rotation sell logs `realized=` (before fees, fills' average vs IB's average cost) as
    scripts/pnl_check.py reads it: without it every rotation day was a CHECK (12-04: scorecard
    +74.28 vs 0 logged exits). No cost or no fill logs no guessed P&L."""
    import importlib.util
    from pathlib import Path

    import etf_dual_momentum_algo as dm

    script = Path(__file__).resolve().parents[3] / "scripts" / "pnl_check.py"
    spec = importlib.util.spec_from_file_location("pnl_check", script)
    pnl_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pnl_check)

    lines = []
    monkeypatch.setattr(dm, "log", lines.append)
    broker.quotes["SCHX"] = {
        "symbol": "SCHX",
        "bid": 28.68,
        "ask": 28.69,
        "last": 28.68,
        "spread_pct": 0.0003,
    }
    broker.positions["SCHX"] = {"symbol": "SCHX", "position": 72, "avgCost": 27.62}
    algo = dm.EtfDualMomentumAlgo()
    algo.backend.http = broker.client()
    algo.holding = "SCHX"

    async def run():
        # The algo's own 72 shares (the ledger) at IB's average cost.
        algo.backend.ledger.add("SCHX", 72)
        assert await algo._sell_holding(await algo.backend.owned_positions())
        fill = broker.orders_of("limit", action="SELL")[-1]["limit_price"]
        want = (fill - 27.62) * 72
        assert f"(fills @ {fill:.2f}) realized={want:+.2f} est." in lines[-1]
        assert [float(v) for v in pnl_check.PNL.findall(lines[-1])] == [round(want, 2)]
        await algo.backend.aclose()

    asyncio.run(run())

    assert dm._realized({"avgCost": 10.0}, 3, 9.5).endswith("realized=-1.50 est.")
    assert dm._realized({"avgCost": 10.0}, 0, 9.5) == ""  # nothing filled
    assert dm._realized({}, 3, 9.5, -2.52).endswith("realized=-2.52 net")  # IB's, no cost needed
    assert dm._realized({}, 3, 9.5) == ""  # no cost: no guessed P&L


def test_dual_momentum_rotation_logs_its_net_from_the_sells_fills(broker, monkeypatch):
    """The rotation sell's line carries IB's realized P&L of its own fills (after both
    commissions, the scorecard's net), not the estimate against IB's average cost."""
    import etf_dual_momentum_algo as dm

    lines = []
    monkeypatch.setattr(dm, "log", lines.append)
    broker.quotes["SCHX"] = {"symbol": "SCHX", "bid": 28.68, "ask": 28.69, "last": 28.68, "spread_pct": 0.0003}  # fmt: skip
    broker.positions["SCHX"] = {"symbol": "SCHX", "position": 72, "avgCost": 27.62}
    algo = dm.EtfDualMomentumAlgo()
    algo.backend.http = broker.client()
    algo.holding = "SCHX"

    async def executions():
        oid = broker.orders[-1]["orderId"]
        return [
            {"symbol": "SCHX", "side": "SLD", "shares": 72.0, "orderId": oid, "realizedPNL": 72.5}
        ]

    monkeypatch.setattr(algo.backend, "executions", executions)

    async def run():
        algo.backend.ledger.add("SCHX", 72)
        assert await algo._sell_holding(await algo.backend.owned_positions())
        assert lines[-1].endswith("realized=+72.50 net"), lines
        await algo.backend.aclose()

    asyncio.run(run())


def test_order_realized_sums_only_a_closing_orders_reported_fills():
    from utils import fills

    rows = [
        {"orderId": 7, "shares": 3.0, "realizedPNL": 1.5},
        {"orderId": 7, "shares": 2.0, "realizedPNL": -0.25},
        {"orderId": 8, "shares": 5.0, "realizedPNL": 99.0},
    ]
    assert fills.order_realized(rows, 7, 5) == 1.25
    assert fills.order_realized(rows, "7", 5) == 1.25  # ids compared as text
    assert fills.order_realized(rows, 7, 6) is None  # not every share's fill is in
    assert fills.order_realized(rows, None, 5) is None
    rows[1] = {"orderId": 7, "shares": 2.0, "realizedPNL": None}  # its report not in yet / opening
    assert fills.order_realized(rows, 7, 5) is None


def test_read_order_realized_waits_only_for_a_pending_report(monkeypatch):
    from utils import fills

    reads = []

    async def no_wait(_):
        return None

    monkeypatch.setattr(fills.asyncio, "sleep", no_wait)
    fill = {"orderId": 7, "shares": 5.0}

    async def late():
        reads.append(1)
        return [fill] if len(reads) == 1 else [fill | {"realizedPNL": 3.0}]

    assert asyncio.run(fills.read_order_realized(late, 7, 5)) == 3.0 and len(reads) == 2
    reads.clear()

    async def none():
        reads.append(1)
        return []

    assert asyncio.run(fills.read_order_realized(none, 7, 5)) is None and len(reads) == 1
    reads.clear()

    async def never():
        reads.append(1)
        return [fill]

    assert asyncio.run(fills.read_order_realized(never, 7, 5, reads=3)) is None and len(reads) == 3


def test_dual_momentum_defaults_are_the_best_tested_configuration():
    """2 / 6 / 12-month mean score with a 1% margin (results/dm_cadence, #83):
    it beat the 12-month / 0.5% rule in the tune and the judge."""
    import etf_dual_momentum_algo as dm

    assert dm.LOOKBACKS == [42, 126, 252] and dm.SWITCH_MARGIN == 0.01


def _dual_momentum_history(broker, spy, efa, bil):
    broker.history["SPY"], broker.history["EFA"], broker.history["BIL"] = (
        daily_bars(spy),
        daily_bars(efa),
        daily_bars(bil),
    )


def test_dual_momentum_lookbacks_rank_on_the_mean_of_several_returns(broker, monkeypatch):
    """EFA leads over 12 months (1 -> 1.4) but SPY over the recent windows: the
    12-month score buys EFA, the mean of the last 1/3/6 months buys SPY."""
    import etf_dual_momentum_algo as dm

    monkeypatch.setattr(dm, "LOOKBACKS", [])

    spy = [100.0] * 170 + [100.0 * 1.002**i for i in range(1, 131)]  # rising late only
    efa = [100.0 * 1.0013**i for i in range(1, 301)]  # rising all along
    bil = [100.0] * 300
    _dual_momentum_history(broker, spy, efa, bil)

    async def target():
        algo = dm.EtfDualMomentumAlgo()
        algo.backend.http = broker.client()
        out = await algo._pick_target()
        await algo.backend.aclose()
        return out

    assert asyncio.run(target()) == "EFA"
    monkeypatch.setattr(dm, "LOOKBACKS", [21, 63, 126])
    assert asyncio.run(target()) == "SPY"


def test_dual_momentum_lookback_score_is_the_mean_return(broker, monkeypatch):
    import etf_dual_momentum_algo as dm

    closes = [100.0 + i for i in range(300)]
    broker.history["SPY"] = daily_bars(closes)
    monkeypatch.setattr(dm, "LOOKBACKS", [10, 20])

    async def run():
        algo = dm.EtfDualMomentumAlgo()
        algo.backend.http = broker.client()
        score = await algo._momentum("SPY")
        assert score == pytest.approx((closes[-1] / closes[-11] + closes[-1] / closes[-21]) / 2 - 1)
        monkeypatch.setattr(dm, "LOOKBACKS", [300])
        assert await algo._momentum("SPY") is None  # 300 bars hold 299 sessions of return
        await algo.backend.aclose()

    asyncio.run(run())


def test_dual_momentum_history_covers_the_longest_lookback(monkeypatch):
    import etf_dual_momentum_algo as dm

    assert dm.history_duration() == "2 Y"  # the default's 252-session window
    monkeypatch.setattr(dm, "LOOKBACKS", [])
    assert dm.history_duration() == "1 Y"
    for lookbacks, want in (([21, 63, 126], "1 Y"), ([252], "2 Y"), ([239], "1 Y"), ([500], "3 Y")):
        monkeypatch.setattr(dm, "LOOKBACKS", lookbacks)
        assert dm.history_duration() == want


def test_dual_momentum_margin_keeps_the_held_fund_until_beaten_by_more(broker, monkeypatch):
    import etf_dual_momentum_algo as dm

    monkeypatch.setattr(dm, "LOOKBACKS", [])

    # SPY +10.0%, EFA +10.8% over the year: 0.8% ahead.
    n = 300
    _dual_momentum_history(
        broker,
        [100 + 10 * i / n for i in range(n)],
        [100 + 10.8 * i / n for i in range(n)],
        [100.0] * n,
    )

    async def target(margin):
        monkeypatch.setattr(dm, "SWITCH_MARGIN", margin)
        algo = dm.EtfDualMomentumAlgo()
        algo.backend.http = broker.client()
        algo.holding = "SPY"
        out = await algo._pick_target()
        await algo.backend.aclose()
        return out

    assert asyncio.run(target(0.005)) == "EFA"
    assert asyncio.run(target(0.02)) == "SPY"


def test_rsi_pullback_buys_a_dip_in_an_uptrend_and_sells_the_bounce(broker, monkeypatch):
    """Inside the late-session window: a sharp 2-day drop above the 200-day
    average buys; a close back above the 5-day average sells. A dip below the
    200-day average, or outside the window, never trades."""
    import rsi_pullback_algo as rp

    clock = {"now": FAKE_NOW.replace(hour=15, minute=51)}
    monkeypatch.setattr(rp, "now_ny", lambda: clock["now"])
    monkeypatch.setattr(rp, "SYMBOLS", ["SPY", "IWM"])

    up = [100 + 0.2 * i for i in range(250)]  # steady uptrend to ~150
    broker.history["SPY"] = daily_bars([*up, up[-1] - 2, up[-1] - 4])  # RSI2 ~3, above MA200
    down = [150 - 0.2 * i for i in range(250)]
    broker.history["IWM"] = daily_bars([*down, down[-1] - 2, down[-1] - 4])  # below MA200
    for symbol, px in (("SPY", 145.70), ("IWM", 96.0)):
        broker.quotes[symbol] = {
            "symbol": symbol,
            "bid": px - 0.01,
            "ask": px + 0.01,
            "last": px,
            "spread_pct": 0.0001,
        }
    assert rp.rsi([*up, up[-1] - 2, up[-1] - 4]) < rp.ENTRY_RSI

    lines: list[str] = []
    monkeypatch.setattr(rp, "log", lines.append)
    algo = rp.RsiPullbackAlgo()
    algo.backend.http = broker.client()

    async def run():
        clock["now"] = FAKE_NOW  # 10:00: outside the window
        await algo._cycle()
        assert broker.orders_of("limit") == []

        clock["now"] = FAKE_NOW.replace(hour=15, minute=51)
        await algo._cycle()
        buys = broker.orders_of("limit", action="BUY")
        assert [b["symbol"] for b in buys] == ["SPY"]  # IWM is below its 200-day
        limit = round(145.71 * (1 + rp.QUOTE_BUFFER_PCT), 2)
        assert buys[0]["limit_price"] == limit
        assert buys[0]["quantity"] == int(rp.NOTIONAL // limit)
        assert algo.held == {"SPY": 1}  # counts the session it was bought in

        await algo._cycle()  # once a day
        assert len(broker.orders_of("limit")) == 1
        (said,) = [x for x in lines if x.startswith("decided:")]  # one line a day
        assert "2 of 2 read, 1 under RSI 10 in an uptrend: SPY" in said
        assert said.endswith("holding 1: SPY")

        # 100 more shares bought by hand are not the algo's to sell.
        own = broker.positions["SPY"]["position"]
        broker.positions["SPY"]["position"] = own + 100
        # Next session: SPY bounces above its 5-day average -> sold.
        broker.history["SPY"] = daily_bars([*up, up[-1] - 2, up[-1] - 4, up[-1] + 1])
        clock["now"] = FAKE_NOW.replace(day=6, hour=15, minute=52)  # Jul 3 is a holiday
        await algo._cycle()
        sells = broker.orders_of("limit", action="SELL")
        assert [(s["symbol"], s["quantity"]) for s in sells] == [("SPY", own)]
        assert algo.held == {} and broker.positions["SPY"]["position"] == 100
        await algo.backend.aclose()

    asyncio.run(run())


def test_rsi_pullback_signal_needs_200_days():
    import rsi_pullback_algo as rp

    flat = [100.0] * 199 + [101.0]
    read = rp.signal(flat)
    assert read is not None and read["uptrend"] and read["above_exit_ma"]
    assert rp.signal(flat[:-10]) is None  # under 200 days: no signal


def test_pairs_stat_arb_divergence_entry_and_convergence_exit(broker, monkeypatch):
    """A two-sigma spread divergence opens long-cheap/short-rich (equal
    dollars); reconvergence closes both legs. Extreme z (past the break
    stop) never opens."""
    import pairs_stat_arb_algo as ps

    monkeypatch.setattr(ps, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(ps, "PAIRS", [("XLK", "QQQ")])

    # 90 aligned days: XLK tracks QQQ with alternating +-0.4% noise, then
    # closes 1% cheap on the last day -> z ~ -2.4 (inside the 2.0..3.5 band).
    qqq = [100 + 0.1 * i for i in range(90)]
    xlk = [q * (1 + (0.004 if i % 2 == 0 else -0.004)) for i, q in enumerate(qqq[:-1])]
    xlk.append(qqq[-1] * 0.99)
    broker.history["QQQ"] = daily_bars(qqq)
    broker.history["XLK"] = daily_bars(xlk)
    broker.quotes["XLK"] = {
        "symbol": "XLK",
        "bid": 107.79,
        "ask": 107.81,
        "last": 107.80,
        "spread_pct": 0.0002,
    }
    broker.quotes["QQQ"] = {
        "symbol": "QQQ",
        "bid": 108.89,
        "ask": 108.91,
        "last": 108.90,
        "spread_pct": 0.0002,
    }

    algo = ps.PairsStatArbAlgo()
    algo.backend.http = broker.client()

    async def run():
        stats = await algo._spread_stats("XLK", "QQQ")
        assert -ps.STOP_Z < stats.z <= -ps.ENTRY_Z, f"test fixture z={stats.z:.2f}"

        await algo._cycle()
        pair = algo.open_pairs[("XLK", "QQQ")]
        assert pair.direction == "long_a"
        buys = broker.orders_of("limit", action="BUY")
        sells = broker.orders_of("limit", action="SELL")
        assert buys[-1]["symbol"] == "XLK"  # cheap leg bought at the ask side
        assert sells[-1]["symbol"] == "QQQ"  # rich leg shorted at the bid side
        assert broker.positions["XLK"]["position"] > 0
        assert broker.positions["QQQ"]["position"] < 0
        # Equal-dollar legs (GGR convention), sized off last daily closes.
        assert buys[-1]["quantity"] == int(ps.LEG_NOTIONAL // xlk[-1])
        assert sells[-1]["quantity"] == int(ps.LEG_NOTIONAL // qqq[-1])

        # Spread reconverges -> close both legs, start the cooldown.
        xlk[-1] = qqq[-1]
        broker.history["XLK"] = daily_bars(xlk)
        await algo._cycle()
        assert ("XLK", "QQQ") not in algo.open_pairs
        assert "XLK" not in broker.positions and "QQQ" not in broker.positions
        assert broker.orders_of("limit", action="SELL")[-1]["symbol"] == "XLK"
        assert broker.orders_of("limit", action="BUY")[-1]["symbol"] == "QQQ"
        assert algo._in_cooldown(("XLK", "QQQ"))

        # A spread past the structural-break stop is stale — never entered.
        xlk[-1] = qqq[-1] * 0.90
        broker.history["XLK"] = daily_bars(xlk)
        algo.cooldowns.clear()
        broker.orders.clear()
        await algo._cycle()
        assert not algo.open_pairs and not broker.orders
        await algo.backend.aclose()

    asyncio.run(run())


def test_order_flow_imbalance_scalp_lifecycle(broker, monkeypatch):
    """Persistent buy-side depth imbalance opens a scalp (with a disaster
    stop); the bid reaching the target exits via cancel-then-sell."""
    import order_flow_imbalance_algo as ofi

    monkeypatch.setattr(ofi, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(ofi, "SYMBOLS", ["SPY"])

    heavy_bids = {
        "bids": [{"price": 500.00, "size": 900}, {"price": 499.99, "size": 700}],
        "asks": [{"price": 500.02, "size": 150}, {"price": 500.03, "size": 100}],
    }
    broker.depth["SPY"] = heavy_bids

    algo = ofi.OrderFlowImbalanceAlgo()
    algo.backend.http = broker.client()

    async def run():
        # The window must fill with persistent imbalance before any entry.
        for i in range(ofi.WINDOW_SAMPLES - 1):
            await algo._cycle()
            assert not algo.active, f"entered before the window filled (cycle {i})"
        await algo._cycle()
        assert "SPY" in algo.active, "persistent imbalance did not trigger entry"
        scalp = algo.active["SPY"]
        limit = round(500.02 * (1 + ofi.QUOTE_BUFFER_PCT), 2)
        assert scalp.entry_price == limit
        assert scalp.shares == int(ofi.TARGET_NOTIONAL // limit)
        disaster = broker.orders_of("stop")[-1]
        assert disaster["stop_price"] == round(limit * (1 - ofi.DISASTER_STOP_PCT), 2)
        assert algo.trades_today == 1

        # Bid reaches the target -> cancel the disaster stop, sell at the bid.
        target = scalp.entry_price * (1 + ofi.TARGET_PCT)
        held = scalp.shares
        broker.depth["SPY"] = {
            "bids": [{"price": round(target + 0.05, 2), "size": 500}],
            "asks": [{"price": round(target + 0.07, 2), "size": 400}],
        }
        await algo._cycle()
        assert "SPY" not in algo.active, "target exit did not fire"
        assert disaster["orderId"] in broker.cancelled
        sells = broker.orders_of("limit", action="SELL")
        assert sells[-1]["quantity"] == held
        assert algo.daily_pnl > 0
        assert algo._in_cooldown("SPY")
        await algo.backend.aclose()

    asyncio.run(run())


def _ofi_scalp(broker, monkeypatch, shares=10, entry=500.0):
    """An order-flow algo holding ``shares`` of SPY behind a resting disaster stop."""
    import order_flow_imbalance_algo as ofi

    monkeypatch.setattr(ofi, "now_ny", lambda: FAKE_NOW)
    algo = ofi.OrderFlowImbalanceAlgo()
    algo.backend.http = broker.client()
    stop = {
        "symbol": "SPY", "action": "SELL", "quantity": shares, "stop_price": 495.0,
        "_kind": "stop", "orderId": 77,
    }  # fmt: skip
    broker.orders.append(stop)
    broker.positions["SPY"] = {"symbol": "SPY", "position": shares, "avgCost": entry}
    algo.backend.ledger.add("SPY", shares)
    scalp = ofi.Scalp("SPY", shares, entry, FAKE_NOW - timedelta(seconds=30), hard_stop_id=77)
    algo.active["SPY"] = scalp
    return ofi, algo, scalp, stop


def test_order_flow_exit_never_sells_what_the_stop_already_sold(broker, monkeypatch):
    """Price gapped through the disaster stop between two polls: the exit
    must not sell again (that would open a short) — it books the stop's fill."""
    ofi, algo, scalp, stop = _ofi_scalp(broker, monkeypatch)
    stop["_filled"] = 10  # the broker stop sold everything
    broker.positions.clear()

    async def run():
        await algo._exit(scalp, 494.0, "stop")
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == []
    assert len(broker.orders_of("stop")) == 1  # nothing re-armed
    assert "SPY" not in algo.active and algo._in_cooldown("SPY")
    disaster = round(500.0 * (1 - ofi.DISASTER_STOP_PCT), 2)
    assert algo.daily_pnl == pytest.approx((disaster - 500.0) * 10)


def test_order_flow_exit_sells_only_what_a_partly_filled_stop_left(broker, monkeypatch):
    _ofi, algo, scalp, stop = _ofi_scalp(broker, monkeypatch)
    stop["_filled"] = 4

    async def run():
        await algo._exit(scalp, 494.0, "stop")
        await algo.backend.aclose()

    asyncio.run(run())
    sells = broker.orders_of("limit", action="SELL")
    assert [o["quantity"] for o in sells] == [6]
    assert "SPY" not in algo.active


def test_order_flow_exit_waits_when_the_stop_cannot_be_read(broker, monkeypatch):
    """Unknown stop fills: don't sell blind; the next poll retries."""
    _ofi, algo, scalp, _stop = _ofi_scalp(broker, monkeypatch)
    broker.orders.clear()  # GET /orders/77 -> 404

    async def run():
        await algo._exit(scalp, 494.0, "stop")
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == []
    assert algo.active["SPY"].hard_stop_id == 77 and scalp.shares == 10


def test_order_flow_partial_exit_rearms_a_stop_for_the_remainder(broker, monkeypatch):
    _ofi, algo, scalp, _stop = _ofi_scalp(broker, monkeypatch)
    broker.fill_qty = 3  # the exit limit only gets 3 of 10

    async def run():
        await algo._exit(scalp, 501.0, "target")
        await algo.backend.aclose()

    asyncio.run(run())
    assert scalp.shares == 7 and "SPY" in algo.active
    assert broker.orders_of("stop")[-1]["quantity"] == 7
    assert scalp.hard_stop_id == broker.orders_of("stop")[-1]["orderId"]
    assert algo.daily_pnl == pytest.approx(scalp.realized) and scalp.realized != 0


def test_top_trade_rate_trail_widths_scale_with_stop():
    """Trail widths scale with stop width and clamp to the absolute bounds."""
    import top_trade_rate_algo as tt

    # Trail widths are stop-width multiples: same R-progress, wider trail for
    # the wilder symbol — and both clamp to the absolute bounds.
    quiet = tt.TopTradeRateAlgo._trail_pct_for_profit(0.010, stop_pct=0.010)  # +1x stop
    wild = tt.TopTradeRateAlgo._trail_pct_for_profit(0.025, stop_pct=0.025)  # +1x stop
    assert quiet < wild
    assert tt.TRAIL_MIN_PCT <= quiet <= wild <= tt.TRAIL_MAX_PCT
    # Deep in profit the trail widens, never past the cap.
    deep = tt.TopTradeRateAlgo._trail_pct_for_profit(0.20, stop_pct=0.025)
    assert deep == tt.TRAIL_MAX_PCT


@pytest.mark.usefixtures("scale_out")
def test_top_trade_rate_failed_trail_never_leaves_position_naked(broker, monkeypatch):
    """A rejected trailing stop (on graduation or on widening) must fall back to
    a live protective order — the old stop is already cancelled by then — and
    the graduation must be retried on the next monitor pass."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)

    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    real_place_trailing = algo.backend.place_trailing
    trail_ok = {"value": False}

    async def flaky_place_trailing(*args, **kwargs):
        return await real_place_trailing(*args, **kwargs) if trail_ok["value"] else None

    monkeypatch.setattr(algo.backend, "place_trailing", flaky_place_trailing)

    async def run():
        # +1.6% with a 1.5% stop width clears the 1.0x graduation trigger.
        pos = tt.ActivePosition(
            symbol="ABC",
            shares=7,
            entry_price=100.0,
            entry_time=FAKE_NOW - timedelta(minutes=10),
            last_market_price=100.0,
            hard_stop_id=50,
        )
        algo.active_positions["ABC"] = pos
        broker.positions["ABC"] = {"symbol": "ABC", "position": 7, "marketPrice": 101.6}

        # Graduation: trail rejected -> hard stop re-armed, still un-graduated.
        await algo.monitor_positions()
        assert 50 in broker.cancelled
        assert not pos.trailing_placed and pos.trailing_id is None
        rearmed = broker.orders_of("stop")[-1]
        assert pos.hard_stop_id == rearmed["orderId"]
        assert rearmed["stop_price"] == round(100.0 * (1 - pos.stop_pct), 2)
        assert rearmed["quantity"] == 7

        # Next pass: the trail goes through and the re-armed stop is cancelled.
        trail_ok["value"] = True
        await algo.monitor_positions()
        assert pos.trailing_placed and pos.trailing_id is not None
        assert rearmed["orderId"] in broker.cancelled
        assert pos.hard_stop_id is None
        first_trail = pos.trail_pct

        # Widen: the wider trail is rejected but the old width is restored.
        broker.positions["ABC"]["marketPrice"] = 103.5  # +2.3x stop width
        calls = {"n": 0}

        async def reject_first(*args, **kwargs):
            calls["n"] += 1
            return None if calls["n"] == 1 else await real_place_trailing(*args, **kwargs)

        monkeypatch.setattr(algo.backend, "place_trailing", reject_first)
        old_trail_id = pos.trailing_id
        await algo.monitor_positions()
        assert old_trail_id in broker.cancelled
        assert pos.trailing_placed and pos.trailing_id not in (None, old_trail_id)
        assert pos.trail_pct == first_trail
        assert broker.orders_of("trailing-stop")[-1]["trailing_percent"] == first_trail

        # Widen where even the restore fails -> fall back to a hard stop.
        trail_ok["value"] = False
        monkeypatch.setattr(algo.backend, "place_trailing", flaky_place_trailing)
        await algo.monitor_positions()
        assert not pos.trailing_placed and pos.trailing_id is None
        assert pos.hard_stop_id == broker.orders_of("stop")[-1]["orderId"]
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_flatten_closes_only_its_own_symbols(broker, monkeypatch):
    """End-of-day flatten must close only this algo's symbols — never
    close-all, which would liquidate other algos' holdings in the account."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)

    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()

    async def run():
        algo.active_positions["ABC"] = tt.ActivePosition(
            symbol="ABC",
            shares=7,
            entry_price=100.0,
            entry_time=FAKE_NOW,
            last_market_price=101.0,
            hard_stop_id=50,
        )
        broker.positions["ABC"] = {"symbol": "ABC", "position": 7}
        # Another algo's holding (e.g. dual momentum) in the same account.
        broker.positions["SPY"] = {"symbol": "SPY", "position": 4}

        await algo._flatten_all()

        assert "ABC" not in broker.positions
        assert "SPY" in broker.positions, "flatten liquidated another algo's position"
        assert 50 in broker.cancelled
        assert not algo.active_positions
        await algo.backend.aclose()

    asyncio.run(run())


def test_news_sentiment_scoring():
    from news_sentiment_algo import score_sentiment

    assert score_sentiment("Acme shares jumps on the open") == (2, False)
    # Report wording amplifies the score x1.5 (rounded away from zero).
    assert score_sentiment("Acme Q3 earnings: revenue jumps") == (6, True)
    assert score_sentiment("Acme cuts guidance for the quarter") == (-4, True)
    assert score_sentiment("Acme to present at investor conference") == (0, False)


def test_news_sentiment_lifecycle(broker, monkeypatch):
    """Existing headlines are baselined (never traded) -> fresh bullish news
    opens a long -> +$3/share arms a broker trail floored at entry+$3 ->
    fresh bearish news force-exits, cancels the trail, starts a cooldown."""
    import news_sentiment_algo as nsa

    monkeypatch.setattr(nsa, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(nsa, "SYMBOLS", ["AAPL"])

    def headline(article_id, text, minutes_ago=5):
        ts = (FAKE_NOW - timedelta(minutes=minutes_ago)).astimezone(UTC)  # as the backend sends
        return {"articleId": article_id, "headline": text, "time": ts.isoformat(sep=" ")}

    broker.quotes["AAPL"] = {
        "symbol": "AAPL",
        "bid": 199.98,
        "ask": 200.02,
        "last": 200.0,
        "spread_pct": 0.0002,
    }
    broker.news["AAPL"] = [headline("old", "Apple beats estimates, raises guidance", 60)]

    algo = nsa.NewsSentimentAlgo()
    algo.backend.http = broker.client()

    async def poll():
        algo._last_news_poll = None  # bypass the news-poll throttle
        await algo._cycle()

    async def run():
        await algo._baseline_seen()
        await poll()
        assert not algo.active and not broker.orders, "traded pre-existing news"

        broker.news["AAPL"].insert(0, headline("new", "Apple Q4 earnings beat, record revenue"))
        await poll()
        pos = algo.active["AAPL"]
        assert pos.entry_price == round(200.02 * (1 + nsa.QUOTE_BUFFER_PCT), 2)
        assert pos.shares == int(nsa.TARGET_NOTIONAL // pos.entry_price)

        broker.positions["AAPL"]["marketPrice"] = pos.entry_price + 3.1
        await algo._cycle()
        assert pos.profit_locked
        trail = broker.orders_of("trailing-stop")[-1]
        assert trail["stop_price"] == round(pos.entry_price + nsa.PROFIT_LOCK_DOLLARS, 2)

        broker.news["AAPL"].insert(0, headline("bad", "Apple downgraded, lowers guidance"))
        await poll()
        assert "AAPL" not in algo.active and "AAPL" not in broker.positions
        assert trail["orderId"] in broker.cancelled
        assert broker.orders_of("limit", "SELL")[-1]["quantity"] == pos.shares
        assert algo._in_cooldown("AAPL")
        await algo.backend.aclose()

    asyncio.run(run())


def test_news_sentiment_logs_an_outside_close_at_the_fills(broker, monkeypatch):
    """12-04: UNH's broker trail filled at 367.34 on the opening print while the last price
    seen was 369.13; the exit line (read by pnl_check) carries the fill, the estimate only
    without fills, and never another algo's fill."""
    import news_sentiment_algo as nsa

    lines = []
    monkeypatch.setattr(nsa, "log", lines.append)
    algo = nsa.NewsSentimentAlgo()
    algo.backend.http = broker.client()
    entry = FAKE_NOW.replace(hour=10, minute=8)

    def pos():
        return nsa.ActivePosition(
            symbol="UNH",
            shares=2,
            entry_price=365.80,
            entry_time=entry,
            last_market_price=369.13,
        )

    fill = {
        "symbol": "UNH",
        "side": "SLD",
        "shares": 2.0,
        "price": 367.34,
        "time": _utc(entry + timedelta(days=1)),
    }

    async def run():
        broker.executions = [{**fill, "orderRef": "algo:news_sentiment"}]
        await algo._finalize_exit("UNH", pos(), "closed externally")
        assert lines[-1] == "[UNH] exited @ 367.34 (fills) pnl=+3.08 (closed externally)"
        broker.executions = [{**fill, "orderRef": "algo:orb"}]  # another algo's sell
        await algo._finalize_exit("UNH", pos(), "closed externally")
        assert lines[-1] == "[UNH] exited @ 369.13 est. pnl=+6.66 (closed externally)"
        await algo.backend.aclose()

    asyncio.run(run())


def test_news_sentiment_reads_headline_times_as_utc(monkeypatch):
    """IB stamps headlines in UTC. Read as New York time, a 4-hour-old
    headline looked 1 hour in the future and passed the age gate."""
    import news_sentiment_algo as nsa

    monkeypatch.setattr(nsa, "now_ny", lambda: FAKE_NOW)  # 10:00 New York = 14:00 UTC
    algo = nsa.NewsSentimentAlgo()
    assert algo._is_fresh({"time": "2026-07-02 13:55:00"})  # IB's bare UTC: 5 min old
    assert algo._is_fresh({"time": "2026-07-02 13:55:00+00:00"})
    assert not algo._is_fresh({"time": "2026-07-02 10:00:00"})  # 4 h old, not "now"
    assert not algo._is_fresh({"time": "2026-07-02 06:00:00-04:00"})


def test_news_sentiment_partial_exit_keeps_and_retries_remainder(broker, monkeypatch):
    """A partially filled exit must keep tracking the unsold shares and keep
    selling them on later ticks — even for a one-shot trigger like bearish news
    — instead of finalizing and abandoning the remainder at the broker."""
    import news_sentiment_algo as nsa

    monkeypatch.setattr(nsa, "now_ny", lambda: FAKE_NOW)
    broker.quotes["AAPL"] = {"symbol": "AAPL", "bid": 199.98, "ask": 200.02, "last": 200.0}
    broker.positions["AAPL"] = {"symbol": "AAPL", "position": 10, "marketPrice": 200.0}

    algo = nsa.NewsSentimentAlgo()
    algo.backend.http = broker.client()
    algo.backend.ledger.add("AAPL", 10)  # its own buy (the monitor reads owned positions)

    async def run():
        pos = nsa.ActivePosition(
            symbol="AAPL", shares=10, entry_price=199.0, entry_time=FAKE_NOW, high_water=200.0
        )
        algo.active["AAPL"] = pos

        broker.fill_qty = 3
        await algo._exit(pos, "RTH", "bearish news")
        assert algo.active.get("AAPL") is pos, "partial exit abandoned the remainder"
        assert pos.shares == 7 and pos.pending_exit == "bearish news"
        assert broker.positions["AAPL"]["position"] == 7
        assert broker.orders_of("limit", "SELL")[-1]["orderId"] in broker.cancelled

        # Next tick retries the pending exit for exactly the remainder.
        broker.fill_qty = None
        await algo._monitor()
        assert "AAPL" not in algo.active and "AAPL" not in broker.positions
        assert broker.orders_of("limit", "SELL")[-1]["quantity"] == 7
        await algo.backend.aclose()

    asyncio.run(run())


def test_fill_limit_counts_shares_filled_while_cancelling(broker):
    """fill_limit cancels an unfilled remainder and re-reads the order, so
    shares that fill while the cancel is in flight are counted."""
    import utils

    async def run(**setup):
        for k, v in setup.items():
            setattr(broker, k, v)
        client = utils.BackendClient(log=lambda m: None)
        client.http = broker.client()
        result = await client.fill_limit("ABC", "BUY", 10, 50.0)
        await client.aclose()
        return result

    full = asyncio.run(run())
    assert full["filled"] == 10 and not broker.cancelled  # nothing to cancel

    raced = asyncio.run(run(fill_qty=4, fill_on_cancel=3))
    assert raced["orderId"] in broker.cancelled
    assert raced["filled"] == 7, "shares filled during the cancel were lost"
    assert broker.positions["ABC"]["position"] == 17

    broker.fill_on_cancel = 0
    broker.fill_qty = 0
    none = asyncio.run(run())
    assert none["filled"] == 0 and none["orderId"] in broker.cancelled


# --- buy_with_stop: entry with attached protective stop ---


def _bws(broker, shares=10, exits=None, **setup):
    import utils

    for k, v in setup.items():
        setattr(broker, k, v)
    client = utils.BackendClient(lambda msg: None)
    client.http = broker.client()

    async def run():
        try:
            return await client.buy_with_stop("ABC", shares, 20.0, 19.5, exits=exits)
        finally:
            await client.aclose()

    return asyncio.run(run())


def test_buy_with_stop_full_fill_keeps_attached_stop(broker):
    result = _bws(broker)
    stops = broker.orders_of("stop")
    assert result["filled"] == 10 and len(stops) == 1
    assert result["stopOrderId"] == stops[0]["orderId"] and stops[0].get("parentId")
    assert broker.cancelled == []
    assert broker.positions["ABC"]["position"] == 10


def test_buy_with_stop_no_fill_leaves_nothing_working(broker):
    result = _bws(broker, fill_all=False)
    parent, stop = broker.orders
    assert result["filled"] == 0 and result["stopOrderId"] is None
    assert set(broker.cancelled) == {parent["orderId"], stop["orderId"]}
    assert "ABC" not in broker.positions


def test_buy_with_stop_partial_fill_resizes_stop(broker):
    """The attached stop covers the full 10 shares; after a 4-share fill it
    must be replaced (cancel-then-place) by a stop for exactly 4."""
    result = _bws(broker, fill_qty=4)
    parent, child, standalone = broker.orders
    assert result["filled"] == 4
    assert broker.cancelled == [parent["orderId"], child["orderId"]]
    assert standalone["_kind"] == "stop" and standalone["quantity"] == 4
    assert standalone["stop_price"] == 19.5
    assert result["stopOrderId"] == standalone["orderId"]


def test_buy_with_stop_replaces_rejected_child(broker):
    result = _bws(broker, dead_stops=True)
    stops = broker.orders_of("stop")
    assert len(stops) == 2 and "parentId" not in stops[1]
    assert result["stopOrderId"] == stops[1]["orderId"] and stops[1]["quantity"] == 10


@pytest.mark.parametrize("overnight, tif", [(True, "GTC"), (False, None)])
def test_an_overnight_entry_s_stop_is_gtc_on_every_path(broker, overnight, tif):
    """The attached stop, the one that replaces it after a partial fill, and the one placed when IB
    rejected it: a DAY stop on any path would leave the position bare the next morning."""
    from utils import BackendClient

    async def enter():
        client = BackendClient(log=lambda m: None, owner="t")
        client.http = broker.client()
        try:
            return await client.enter_with_stop("ABC", "BUY", 10, 20.0, 19.5, overnight=overnight)
        finally:
            await client.aclose()

    asyncio.run(enter())
    entry = broker.orders_of("limit")[-1]
    assert entry.get("exit_tif") == tif and "tif" not in entry  # the entry itself is a DAY order
    broker.fill_qty = 4
    result = asyncio.run(enter())
    stop = broker.orders_of("stop")[-1]
    assert (stop["orderId"], stop["quantity"], stop.get("tif")) == (result["stopOrderId"], 4, tif)
    broker.fill_qty, broker.dead_stops = None, True
    result = asyncio.run(enter())
    stop = broker.orders_of("stop")[-1]
    assert (stop["orderId"], stop["quantity"], stop.get("tif")) == (result["stopOrderId"], 10, tif)


# --- top trade rate: loss-avoidance guards and trade journal ---


def _zigzag(start: float, n: int = 40, up: float = 0.005, down: float = 0.002) -> list[dict]:
    """1-min bars trending at +`up`/-`down` (fractions of price) alternately:
    a clean uptrend (RSI ~66, ROC well above threshold) or, with up < down, a
    downtrend."""
    bars, px = [], start
    for i in range(n):
        nxt = px * (1 + (up if i % 2 == 0 else -down))
        bars.append(
            {
                "date": f"{DAY} 09:{30 + i // 60:02d}:{i % 60:02d}",
                "open": px,
                "high": max(px, nxt) * 1.0005,
                "low": min(px, nxt) * 0.9995,
                "close": nxt,
                "volume": 10000,
            }
        )
        px = nxt
    return bars


def _ttr_market(broker, symbols):
    for s in symbols:
        broker.history[s] = _zigzag(50.0)
        last = broker.history[s][-1]["close"]
        broker.quotes[s] = {
            "symbol": s,
            "bid": round(last - 0.01, 2),
            "ask": round(last + 0.01, 2),
            "last": last,
            "spread_pct": 0.0004,
        }
        _ttr_book(broker, s, 0.0)


def _ttr_book(broker, symbol, lean):
    """A book with imbalance ``lean`` in [-1, 1] at every level."""
    bid_size, ask_size = 100 * (1 + lean), 100 * (1 - lean)
    broker.depth[symbol] = {
        "bids": [{"price": 49.99 - i * 0.01, "size": bid_size} for i in range(5)],
        "asks": [{"price": 50.01 + i * 0.01, "size": ask_size} for i in range(5)],
    }


def _ttr_algo(broker, monkeypatch, now=FAKE_NOW):
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: now)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    return tt, algo


def _ttr_signal(algo, symbols, polls=None):
    """One scan, then enough book polls to fill the imbalance window."""
    import top_trade_rate_algo as tt

    async def run():
        await algo.refresh_watch(symbols)
        for _ in range(tt.IMBALANCE_WINDOW if polls is None else polls):
            await algo.poll_depth()
        await algo.backend.aclose()

    asyncio.run(run())


def _utc(dt):
    return dt.astimezone(ZoneInfo("UTC")).isoformat()


def _ttr_journal_algo(broker, monkeypatch):
    from utils import run_logger

    tt, algo = _ttr_algo(broker, monkeypatch)
    rows = []
    monkeypatch.setattr(run_logger, "append_journal", lambda prefix, row: rows.append(row))
    return tt, algo, rows


def _ttr_saved_trade(tt, symbol="ABC"):
    return tt.ActivePosition(
        symbol=symbol,
        shares=10,
        entry_price=100.0,
        entry_time=FAKE_NOW - timedelta(minutes=30),
        stop_pct=0.01,
        features={"imbalance": 0.7},
    )


def _ttr_fills(sold_at=None):
    symbol = "ABC"
    return [
        {
            "symbol": symbol,
            "side": "BOT",
            "shares": 10,
            "price": 100.0,
            "commission": 1.0,
            "time": _utc(FAKE_NOW - timedelta(minutes=30)),
        },
        {
            "symbol": symbol,
            "side": "SLD",
            "shares": 10,
            "price": 99.0,
            "commission": 1.0,
            "orderRef": "manual:dashboard",
            "time": _utc(sold_at or FAKE_NOW - timedelta(minutes=10)),
        },
    ]


def test_top_trade_rate_journals_trade_closed_while_stopped(broker, monkeypatch):
    """A saved trade the broker no longer holds is journaled once from its real
    fills on the next start, without touching this run's daily P&L."""
    tt, first, rows = _ttr_journal_algo(broker, monkeypatch)
    first.active_positions["ABC"] = _ttr_saved_trade(tt)
    first._save_open_trades()

    broker.executions = _ttr_fills()
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()

    async def run():
        algo._offline_trades = algo._load_open_trades()
        await algo._journal_offline_closes()
        await algo.backend.aclose()

    asyncio.run(run())
    (row,) = rows
    assert row["reason"] == "closed_while_stopped" and row["pnl_source"] == "fills"
    assert row["net_pnl"] == -12.0 and row["commission"] == 2.0 and row["exit_price"] == 99.0
    assert row["exit_time"] == "09:50:00" and row["minutes_held"] == 20.0
    assert row["imbalance"] == 0.7
    assert algo.daily_pnl == 0.0
    assert algo._load_open_trades() == {}, "would be journaled again on the next start"


def test_top_trade_rate_offline_close_needs_a_broker_answer(broker, monkeypatch):
    """A failed read isn't a closed position: the trade is kept and retried. A
    position still held is left for adoption, and no fills means approximate."""
    tt, algo, rows = _ttr_journal_algo(broker, monkeypatch)
    algo._offline_trades = {"ABC": _ttr_saved_trade(tt), "HLD": _ttr_saved_trade(tt, "HLD")}
    algo._offline_trades["ABC"].last_market_price = 98.0
    broker.positions = {"HLD": {"symbol": "HLD", "position": 10, "marketPrice": 100.0}}

    async def run():
        real_get = algo.backend.get

        async def down(path, **kwargs):
            return None

        monkeypatch.setattr(algo.backend, "get", down)
        await algo._journal_offline_closes()
        assert not rows and set(algo._offline_trades) == {"ABC", "HLD"}

        monkeypatch.setattr(algo.backend, "get", real_get)
        await algo._journal_offline_closes()
        await algo.backend.aclose()

    asyncio.run(run())
    (row,) = rows
    assert row["symbol"] == "ABC" and row["pnl_source"] == "approx" and row["net_pnl"] == -20.0
    assert not algo._offline_trades


def test_top_trade_rate_exit_in_run_is_not_journaled_again(broker, monkeypatch):
    """An exit the running algo books clears the saved trade right away."""
    tt, algo, rows = _ttr_journal_algo(broker, monkeypatch)
    algo.active_positions["ABC"] = _ttr_saved_trade(tt)
    algo._save_open_trades()
    broker.executions = _ttr_fills()

    async def run():
        await algo._handle_exit("ABC", algo.active_positions["ABC"], "stop")
        await algo.backend.aclose()

    asyncio.run(run())
    assert len(rows) == 1 and algo._load_open_trades() == {}


def test_top_trade_rate_excursion_comes_from_bars(broker, monkeypatch):
    """MFE/MAE use the bars inside the trade plus the exit price: bars overlapping
    the entry or exit minute, or outside the trade, don't count."""
    tt, algo, rows = _ttr_journal_algo(broker, monkeypatch)
    algo.active_positions["ABC"] = _ttr_saved_trade(tt)
    broker.executions = _ttr_fills(sold_at=FAKE_NOW - timedelta(minutes=9, seconds=30))
    entry = FAKE_NOW - timedelta(minutes=30)
    exit_minute = FAKE_NOW - timedelta(minutes=10)

    def bar(start, high, low):
        return {"date": str(start), "high": high, "low": low}

    broker.history["ABC"] = [
        bar(entry - timedelta(minutes=5), 200.0, 1.0),  # before the trade
        bar(entry - timedelta(seconds=30), 150.0, 50.0),  # overlaps the entry
        bar(entry + timedelta(minutes=1), 100.5, 99.8),
        bar(entry + timedelta(minutes=2), 100.6, 99.5),
        bar(exit_minute, 120.0, 80.0),  # overlaps the exit
        bar(exit_minute + timedelta(minutes=1), 300.0, 5.0),  # after the trade
        {"date": "not a date", "high": 999.0, "low": 0.1},
    ]

    async def run():
        await algo._handle_exit("ABC", algo.active_positions["ABC"], "stop")
        await algo.backend.aclose()

    asyncio.run(run())
    (row,) = rows
    assert row["mfe_r"] == 0.6, "best bar inside the trade"
    assert row["mae_r"] == -1.0, "the exit price is worse than any bar inside the trade"


def test_positions_keeps_the_last_snapshot_through_a_failed_read(broker, monkeypatch):
    """A blip must not look like every position closing: algos treat a missing
    symbol as closed and cancel its stops."""
    _, algo = _ttr_algo(broker, monkeypatch)
    backend = algo.backend
    broker.positions["ABC"] = {"symbol": "ABC", "position": 10, "marketPrice": 100.0}

    async def down(path, **kwargs):
        return None

    async def run():
        assert await backend.positions_or_none() == broker.positions
        real_get = backend.get
        monkeypatch.setattr(backend, "get", down)
        assert await backend.positions_or_none() is None
        assert set(await backend.positions()) == {"ABC"}
        monkeypatch.setattr(backend, "get", real_get)
        await backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_failed_positions_read_keeps_stops(broker, monkeypatch):
    """A failed read leaves tracked positions and their stops alone, including
    one opened since the last good read, on the monitor and flatten paths."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    pos = _ttr_saved_trade(tt)
    pos.hard_stop_id = 555
    algo.active_positions["ABC"] = pos
    broker.positions["ABC"] = {"symbol": "ABC", "position": 10, "marketPrice": 100.0}

    async def down(path, **kwargs):
        return None

    async def run():
        real_get = algo.backend.get

        async def get(path, **kwargs):
            return await down(path) if path == "/positions/" else await real_get(path, **kwargs)

        monkeypatch.setattr(algo.backend, "get", get)
        await algo.monitor_positions()
        await algo._flatten_all()
        await algo.backend.aclose()

    asyncio.run(run())
    assert "ABC" in algo.active_positions
    assert not broker.cancelled


def test_top_trade_rate_stop_and_restart_journals_the_trade_once(broker, monkeypatch):
    """The whole flow through run(): a stop saves the open trade, it's closed
    while stopped, and the next two starts journal it exactly once."""
    tt, first, rows = _ttr_journal_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "MONITOR_INTERVAL_SECONDS", 0.01)
    first.active_positions["ABC"] = _ttr_saved_trade(tt)
    broker.positions["ABC"] = {"symbol": "ABC", "position": 10, "marketPrice": 100.0}

    async def run_briefly(algo):
        algo.backend.http = broker.client()
        task = asyncio.create_task(algo.run())
        await asyncio.sleep(0.1)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await algo.backend.aclose()

    asyncio.run(run_briefly(first))
    assert "ABC" in first._load_open_trades(), "the stop must leave the trade saved"
    assert not rows

    broker.positions.clear()
    broker.executions = _ttr_fills()
    asyncio.run(run_briefly(tt.TopTradeRateAlgo()))
    asyncio.run(run_briefly(tt.TopTradeRateAlgo()))
    (row,) = rows
    assert row["symbol"] == "ABC" and row["reason"] == "closed_while_stopped"
    assert row["net_pnl"] == -12.0


def test_top_trade_rate_flatten_books_the_real_fills(broker, monkeypatch):
    """Executions lag our own close: wait for them instead of booking an estimate,
    so daily P&L and the journal carry the real loss and fees."""
    tt, algo, rows = _ttr_journal_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "FILL_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(tt, "FILL_POLL_SECONDS", 0.01)
    pos = _ttr_saved_trade(tt)
    pos.last_market_price = 100.0  # the stale price an estimate would use
    algo.active_positions["ABC"] = pos
    broker.positions["ABC"] = {"symbol": "ABC", "position": 10, "marketPrice": 100.0}
    fills = _ttr_fills(sold_at=FAKE_NOW)
    answers = [[], [fills[0]], [fills[0], {**fills[1], "commission": None}], fills]

    async def executions():
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(algo.backend, "executions", executions)

    async def run():
        await algo._flatten_all()
        await algo.backend.aclose()

    asyncio.run(run())
    (row,) = rows
    assert row["pnl_source"] == "fills" and row["net_pnl"] == -12.0 and row["commission"] == 2.0
    assert algo.daily_pnl == -12.0


def test_top_trade_rate_broker_stop_exit_does_not_wait(broker, monkeypatch):
    """Only our own closes wait: a stop that fired mustn't delay the monitor."""
    tt, algo, rows = _ttr_journal_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "FILL_WAIT_SECONDS", 60.0)
    algo.active_positions["ABC"] = _ttr_saved_trade(tt)
    broker.executions = []

    async def run():
        await asyncio.wait_for(algo.monitor_positions(), 2)
        await algo.backend.aclose()

    asyncio.run(run())
    assert rows[0]["pnl_source"] == "approx"


def test_top_trade_rate_journal_labels_who_closed_the_trade(broker, monkeypatch):
    """A close from the dashboard or TWS is "manual", even after a take-profit of
    ours; an untagged order placed in TWS counts too. Our own fills keep the
    reason, and a flatten the user asked for isn't labelled end of day."""
    tt, algo, rows = _ttr_journal_algo(broker, monkeypatch)
    fills = _ttr_fills()  # the helper's exit is tagged manual:dashboard
    take_profit = {
        **fills[1],
        "shares": 5,
        "orderRef": tt.ORDER_REF,
        "time": _utc(FAKE_NOW - timedelta(minutes=20)),
    }

    def exit_with(ref, *earlier):
        return [fills[0], *earlier, {**fills[1], "orderRef": ref}]

    async def run():
        cases = [
            (exit_with("manual:dashboard", take_profit), "manual"),
            (exit_with("manual:mcp"), "manual"),
            (exit_with(None), "manual"),
            (exit_with(tt.ORDER_REF), "stop"),
        ]
        for executions, expected in cases:
            broker.executions = executions
            await algo._handle_exit("ABC", _ttr_saved_trade(tt), "stop")
            assert rows.pop()["reason"] == expected

        for requested, expected in ((False, "eod"), (True, "flatten")):
            algo.active_positions["ABC"] = _ttr_saved_trade(tt)
            broker.positions["ABC"] = {"symbol": "ABC", "position": 10, "marketPrice": 100.0}
            broker.executions = exit_with(tt.ORDER_REF)
            if requested:
                await algo.flatten_owned()
            else:
                await algo._flatten_all()
            assert rows.pop()["reason"] == expected
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_books_only_its_own_fills(broker, monkeypatch):
    """Paper 2026-11-27: order flow traded SOXX while top trade rate held 3
    shares, and its settle summed every SOXX fill since the entry: a 3-share
    exit booked +1269.83 (journal R +219, daily P&L +1182.94; the scorecard
    says +4.50). Another algo's fills are left out, a hand close (untagged)
    still counts, and the exit is capped at the position's shares."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    entered = FAKE_NOW - timedelta(minutes=80)

    def fill(side, shares, price, minutes, ref):
        return {"symbol": "SOXX", "side": side, "shares": shares, "price": price, "commission": 1.0,
                "time": _utc(entered + timedelta(minutes=minutes)), "orderRef": ref, "execId": f"{side}{minutes}"}  # fmt: skip

    broker.executions = [
        fill("BOT", 3, 128.80, 0, "algo:top_trade_rate"),
        fill("BOT", 38, 131.00, 30, "algo:order_flow_imbalance"),
        fill("SLD", 38, 132.30, 79, "algo:order_flow_imbalance"),
        fill("SLD", 3, 132.29, 80, "algo:top_trade_rate"),
        fill("SLD", 2, 132.40, 81, None),  # someone's hand close after ours: not this trade
    ]
    pos = tt.ActivePosition(
        symbol="SOXX", shares=3, entry_price=128.80, entry_time=entered, stop_pct=0.015
    )

    async def run():
        algo.backend.http = broker.client()
        real = await algo._real_fills("SOXX", pos)
        await algo.backend.aclose()
        return real

    real = asyncio.run(run())
    assert real["exit_price"] == 132.29 and not real["manual"]
    assert round(real["gross"], 2) == round(3 * (132.29 - 128.80), 2) and real["commission"] == 2.0

    # Closed by hand (untagged), the exit still counts, as a manual one.
    broker.executions = [broker.executions[0], {**broker.executions[4], "shares": 3}]
    real = asyncio.run(run())
    assert real["manual"] and round(real["gross"], 2) == round(3 * (132.40 - 128.80), 2)


def test_top_trade_rate_journal_uses_real_fills(broker, monkeypatch):
    """Exits are booked from /orders/executions (real exit price and
    commissions), and each closed trade writes a journal row with R, MFE/MAE,
    reason and the entry features."""
    import top_trade_rate_algo as tt

    from utils import run_logger

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    rows = []
    monkeypatch.setattr(run_logger, "append_journal", lambda prefix, row: rows.append(row))
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    entered = FAKE_NOW - timedelta(minutes=12)
    broker.executions = [
        {
            "symbol": "ABC",
            "side": "BOT",
            "shares": 10,
            "price": 100.0,
            "commission": 1.0,
            "time": _utc(entered),
        },
        {
            "symbol": "ABC",
            "side": "SLD",
            "shares": 5,
            "price": 100.8,
            "commission": 1.0,
            "time": _utc(entered + timedelta(minutes=4)),
        },
        {
            "symbol": "ABC",
            "side": "SLD",
            "shares": 5,
            "price": 100.0,
            "commission": 1.0,
            "time": _utc(FAKE_NOW),
        },
        # An earlier, unrelated round trip in the same symbol is ignored.
        {
            "symbol": "ABC",
            "side": "SLD",
            "shares": 7,
            "price": 90.0,
            "commission": 1.0,
            "time": _utc(entered - timedelta(hours=1)),
        },
    ]

    async def run():
        pos = tt.ActivePosition(
            symbol="ABC",
            shares=5,
            entry_price=100.0,
            entry_time=entered,
            stop_pct=0.01,
            initial_shares=10,
            high_price=101.2,
            low_price=99.6,
            breakeven_moved=True,
            scaled_out=True,
            booked_pnl=4.0,  # the scale-out, already in daily_pnl
            features={"imbalance": 0.71, "imbalance_last": 0.64, "category": "Software"},
        )
        algo.active_positions["ABC"] = pos
        algo.daily_pnl = 4.0
        algo._pnl_date = FAKE_NOW.date()  # same session: no daily reset
        await algo.monitor_positions()  # broker shows ABC flat -> breakeven stop fired
        assert "ABC" not in algo.active_positions
        # gross = 5*0.8 + 5*0.0 = 4.0; fees 3.0 -> net 1.0; daily P&L now 1.0
        assert abs(algo.daily_pnl - 1.0) < 1e-9
        (row,) = rows
        assert row["reason"] == "breakeven-stop" and row["pnl_source"] == "fills"
        assert row["net_pnl"] == 1.0 and row["commission"] == 3.0
        assert row["exit_price"] == 100.4 and row["shares"] == 10
        assert row["risk_usd"] == 10.0 and row["r_multiple"] == 0.1
        assert row["mfe_r"] == 1.2 and row["mae_r"] == -0.4
        assert row["imbalance"] == 0.71 and row["category"] == "Software"
        await algo.backend.aclose()

    asyncio.run(run())


# --- top trade rate: broker-managed exits ---

NATIVE = {
    "oca_type": 2,
    "stop_adjust_trigger_price": 20.25,
    "stop_adjust_stop_price": 20.0,
    "stop_adjust_trailing_amount": 0.33,
}


def test_buy_with_stop_keeps_broker_exits_only_on_clean_fill(broker):
    full = _bws(broker, exits=NATIVE)
    stop = broker.orders_of("stop")[-1]
    assert full["native"] is True
    assert full["stopOcaGroup"] == stop["_oca_group"], "must use TWS's name for the group"
    assert stop["stop_adjust_trailing_amount"] == 0.33 and stop["quantity"] == 10
    assert not broker.orders_of("limit", "SELL"), "no attached take-profit child"


def test_buy_with_stop_drops_broker_exits_on_partial_fill(broker):
    partial = _bws(broker, exits=NATIVE, fill_qty=4)
    assert partial["native"] is False and partial["stopOcaGroup"] is None
    assert broker.orders_of("stop")[-1]["quantity"] == 4  # plain replacement stop


def test_buy_with_stop_drops_broker_exits_when_stop_is_dead(broker):
    dead = _bws(broker, exits=NATIVE, dead_stops=True)
    assert dead["native"] is False and dead["stopOcaGroup"] is None
    assert broker.orders_of("stop")[-1]["quantity"] == 10  # standalone replacement


@pytest.mark.usefixtures("scale_out")
def test_top_trade_rate_native_exit_lifecycle(broker, monkeypatch):
    """Entry: bracket with a full-size adjustable stop (trail from entry at
    +0.5R), then a half take-profit at +0.5R placed into the stop's
    TWS-named OCA group. The monitor books the take-profit fill, records the
    conversion to a trail, and widens it in tiers sized to the runner."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(tt, "NATIVE_EXITS", True)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    broker.quotes["ABC"] = {
        "symbol": "ABC",
        "bid": 49.99,
        "ask": 50.0,
        "last": 50.0,
        "spread_pct": 0.0002,
    }

    async def run():
        assert await algo._open_position("ABC", 10, 50.0, 0.02)
        limit = round(50.0 * (1 + tt.QUOTE_BUFFER_PCT), 2)  # 50.05
        r = limit - round(limit * 0.98, 2)
        stop = broker.orders_of("stop")[-1]
        assert stop["quantity"] == 10
        assert stop["stop_adjust_trigger_price"] == round(limit + 0.5 * r, 2)
        start = stop["stop_adjust_stop_price"]  # break-even after all costs, not the entry
        assert _covers_costs(start, limit, 1, 10) and start < stop["stop_adjust_trigger_price"]
        assert stop["stop_adjust_trailing_amount"] == round(0.66 * r, 2)
        tp = broker.orders_of("limit", "SELL")[-1]
        assert (tp["quantity"], tp["limit_price"]) == (5, stop["stop_adjust_trigger_price"])
        assert (tp["oca_group"], tp["oca_type"]) == (stop["_oca_group"], 2)
        assert tp["wait_fill"] is False  # rests at the target
        pos = algo.active_positions["ABC"]
        assert pos.native and pos.tp_id == tp["orderId"] and pos.tp_remaining == 5

        # Broker take-profit fills: position shrinks to the runner.
        broker.positions["ABC"].update(position=5, marketPrice=tp["limit_price"] + 0.05)
        await algo.monitor_positions()
        assert pos.shares == 5 and pos.scaled_out and pos.tp_id is None
        assert algo.daily_pnl > 0
        # Same pass: trigger reached -> the stop is now a trail from entry.
        assert pos.trailing_placed and pos.breakeven_moved and pos.trailing_id == stop["orderId"]
        assert len(broker.orders_of("limit", "SELL")) == 1, "software sold on top of the broker"

        # Runner reaches +2.3R: trail widened by cancel/replace, sized to 5.
        broker.positions["ABC"]["marketPrice"] = round(limit * (1 + 2.3 * 0.02), 2)
        await algo.monitor_positions()
        assert stop["orderId"] in broker.cancelled
        widened = broker.orders_of("trailing-stop")[-1]
        assert widened["quantity"] == 5 and widened["trailing_percent"] > pos.stop_pct * 66
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_ladder_stop_levels():
    """X5: the stop wants the all-cost break-even once the price is 0.05 R past it, then +0.25 R
    from +0.5 R (whichever is tighter), and nothing before; mirrored for shorts."""
    import top_trade_rate_algo as tt

    # long: entry 100, R 2.00, break-even line 100.30
    assert tt.ladder_stop(1, 100.0, 2.0, 100.39, 100.30) is None  # 0.045 R past the line
    assert tt.ladder_stop(1, 100.0, 2.0, 100.40, 100.30) == 100.30  # 0.05 R past it
    assert tt.ladder_stop(1, 100.0, 2.0, 100.99, 100.30) == 100.30  # lock not yet (0.495 R)
    assert tt.ladder_stop(1, 100.0, 2.0, 101.00, 100.30) == 100.50  # +0.5 R: lock +0.25 R
    assert (
        tt.ladder_stop(1, 100.0, 2.0, 101.00, 100.70) == 100.70
    )  # costs above the lock: break-even
    # short: entry 50, R 1.00, break-even line 49.85
    assert tt.ladder_stop(-1, 50.0, 1.0, 49.81, 49.85) is None
    assert tt.ladder_stop(-1, 50.0, 1.0, 49.80, 49.85) == 49.85
    assert tt.ladder_stop(-1, 50.0, 1.0, 49.50, 49.85) == 49.75


def test_top_trade_rate_ladder_native_lifecycle(broker, monkeypatch):
    """X5 on a real entry: IB's adjustable stop moves the stop to the all-cost break-even (a plain
    stop, no trail) 0.05 R past it; at +0.5 R the software locks +0.25 R (cancel, then place);
    a dip never loosens it; at +1.5 R a 0.5 R trail replaces it, widened from the 3.3 R tier."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(tt, "NATIVE_EXITS", True)
    assert tt.EXIT_LADDER  # the default
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    broker.quotes["ABC"] = {
        "symbol": "ABC",
        "bid": 49.99,
        "ask": 50.0,
        "last": 50.0,
        "spread_pct": 0.0002,
    }

    async def run():
        assert await algo._open_position("ABC", 10, 50.0, 0.02)
        pos = algo.active_positions["ABC"]
        limit = round(50.0 * (1 + tt.QUOTE_BUFFER_PCT), 2)
        r_limit = limit - round(limit * 0.98, 2)
        stop = broker.orders_of("stop")[-1]
        start = stop["stop_adjust_stop_price"]
        assert _covers_costs(start, limit, 1, 10)
        assert stop["stop_adjust_trigger_price"] == round(start + 0.05 * r_limit, 2)
        assert not stop.get("stop_adjust_trailing_amount")  # a plain stop move, not a trail
        assert not broker.orders_of("limit", "SELL")  # no take-profit: the whole position rides
        r = pos.entry_price * pos.stop_pct
        n_stops = len(broker.orders_of("stop"))

        async def at(price):
            broker.positions["ABC"]["marketPrice"] = round(price, 2)
            await algo.monitor_positions()

        await at(stop["stop_adjust_trigger_price"])  # IB moved the stop: nothing to send
        assert pos.breakeven_moved and pos.stop_at == pos.breakeven_level()
        assert not broker.cancelled and len(broker.orders_of("stop")) == n_stops

        await at(pos.entry_price + 0.6 * r)  # lock
        assert broker.cancelled == [stop["orderId"]]
        lock = broker.orders_of("stop")[-1]
        want = max(round(pos.entry_price + 0.25 * r, 2), pos.breakeven_level())
        assert (lock["stop_price"], lock["quantity"]) == (want, 10) and pos.stop_at == want

        await at(pos.entry_price + 0.3 * r)  # a dip: the stop stays
        assert len(broker.orders_of("stop")) == n_stops + 1 and len(broker.cancelled) == 1

        await at(pos.entry_price + 1.6 * r)  # the trail
        assert lock["orderId"] in broker.cancelled
        trail = broker.orders_of("trailing-stop")[-1]
        assert (
            trail["trailing_percent"] == round(0.5 * pos.stop_pct * 100, 2) and pos.trailing_placed
        )

        await at(pos.entry_price + 3.4 * r)  # the 3.3 R tier: 1.33 R
        assert broker.orders_of("trailing-stop")[-1]["trailing_percent"] == round(
            1.33 * pos.stop_pct * 100, 2
        )
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_ladder_trail_never_starts_below_the_lock(broker, monkeypatch):
    """Graduation keys on the best price: one delayed a pass (a cancel IB hadn't confirmed) that
    runs after a retrace must not start the % trail off the current price, below the +0.25 R
    lock; the trail is floored at the lock, and so is each widened trail."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(tt, "NATIVE_EXITS", True)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    broker.quotes["ABC"] = {
        "symbol": "ABC",
        "bid": 49.99,
        "ask": 50.0,
        "last": 50.0,
        "spread_pct": 0.0002,
    }
    real_cancel = algo.backend.cancel_confirmed
    hold = {"on": False}

    async def cancel_confirmed(order_id, symbol, signed):
        return "pending" if hold["on"] else await real_cancel(order_id, symbol, signed)

    monkeypatch.setattr(algo.backend, "cancel_confirmed", cancel_confirmed)

    async def run():
        assert await algo._open_position("ABC", 10, 50.0, 0.02)
        pos = algo.active_positions["ABC"]
        r = pos.entry_price * pos.stop_pct

        async def at(price):
            broker.positions["ABC"]["marketPrice"] = round(price, 2)
            await algo.monitor_positions()

        await at(pos.entry_price + 0.6 * r)  # the lock
        lock = pos.stop_at
        assert lock >= round(pos.entry_price + 0.25 * r, 2)

        hold["on"] = True
        await at(pos.entry_price + 1.6 * r)  # +1.5 R reached, the lock's cancel not confirmed
        assert not pos.trailing_placed and not broker.orders_of("trailing-stop")
        hold["on"] = False
        await at(pos.entry_price + 0.3 * r)  # graduates next pass, after a retrace
        trail = broker.orders_of("trailing-stop")[-1]
        assert pos.trailing_placed and trail["stop_price"] == lock  # not 0.5 R under +0.3 R

        await at(pos.entry_price + 3.4 * r)  # widened at the 3.3 R tier: still floored
        assert broker.orders_of("trailing-stop")[-1]["stop_price"] == lock
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_ladder_lock_never_below_ibs_break_even_move(broker, monkeypatch):
    """IB moves the stop to the level the entry sent (priced off the limit). On a fill better
    than the limit that level sits past the break-even recomputed off the fill: the algo must
    record IB's level, so a +0.25 R lock under it is not placed (it would loosen the stop)."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    pos = tt.ActivePosition(
        symbol="ABC", shares=100, entry_price=50.0, entry_time=FAKE_NOW - timedelta(minutes=1),
        stop_pct=0.02, last_market_price=50.0, hard_stop_id=7, native=True,
    )  # fmt: skip
    lock = round(50.0 + 0.25 * 1.0, 2)
    assert pos.breakeven_level() < lock  # off the fill the lock would look like a tightening
    ib_level = round(lock + 0.05, 2)  # IB's level, off the limit: past the lock
    pos.adjust_stop, pos.adjust_trigger = ib_level, round(ib_level + 0.05, 2)
    algo.active_positions["ABC"] = pos
    broker.positions["ABC"] = {
        "symbol": "ABC",
        "position": 100,
        "avgCost": 50.0,
        "marketPrice": 50.6,
    }
    placed = []
    real = algo.backend.place_stop

    async def place_stop(symbol, shares, price, action="SELL", **kw):
        placed.append(price)
        return await real(symbol, shares, price, action, **kw)

    monkeypatch.setattr(algo.backend, "place_stop", place_stop)

    async def run():
        await algo.monitor_positions()  # +0.6 R: past IB's trigger and the lock's arm
        assert pos.breakeven_moved and pos.stop_at == ib_level
        assert placed == []  # the lock would sit under IB's stop: nothing replaced
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_ladder_failed_move_keeps_the_old_stop(broker, monkeypatch):
    """A ladder move IB refuses puts the previous stop back: the position is never naked."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    pos = tt.ActivePosition(
        symbol="ABC", shares=10, entry_price=50.0, entry_time=FAKE_NOW - timedelta(minutes=1),
        stop_pct=0.02, last_market_price=50.0, hard_stop_id=7,
    )  # fmt: skip
    algo.active_positions["ABC"] = pos
    broker.positions["ABC"] = {
        "symbol": "ABC",
        "position": 10,
        "avgCost": 50.0,
        "marketPrice": 50.6,
    }
    real = algo.backend.place_stop
    asked = []

    async def refuse_the_lock(symbol, shares, price, action="SELL", **kw):
        asked.append(price)
        return None if len(asked) == 1 else await real(symbol, shares, price, action, **kw)

    monkeypatch.setattr(algo.backend, "place_stop", refuse_the_lock)

    async def run():
        await algo.monitor_positions()
        assert asked == [max(50.25, pos.breakeven_level()), pos.stop_level()]
        assert pos.hard_stop_id is not None and pos.stop_at == 0.0  # back at the initial stop
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_short_time_stop_keeps_its_arm_under_the_ladder(broker, monkeypatch):
    """The ladder moves a short's stop to break-even long before +0.5 R; ST10 still closes a
    short that never reached +0.5 R, as it was forward-tested."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    algo = tt.TopTradeRateAlgo()
    old = FAKE_NOW - timedelta(seconds=tt.SHORT_TIME_STOP + 60)
    pos = _ttr_short(tt, entry_time=old, breakeven_moved=True, low_price=49.8)  # +0.2 R best
    assert algo._short_time_up(pos)
    assert not algo._short_time_up(
        _ttr_short(tt, entry_time=old, breakeven_moved=True, low_price=49.5)
    )


def test_top_trade_rate_default_exits_ride_the_whole_position(broker, monkeypatch):
    """By default nothing is scaled out: the bracket carries only the
    adjustable stop, which IB turns at +0.5R into a trail from the entry one
    stop width behind the high."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    broker.quotes["ABC"] = {
        "symbol": "ABC",
        "bid": 49.99,
        "ask": 50.0,
        "last": 50.0,
        "spread_pct": 0.0002,
    }

    async def run():
        assert await algo._open_position("ABC", 10, 50.0, 0.02)
        limit = round(50.0 * (1 + tt.QUOTE_BUFFER_PCT), 2)
        r = limit - round(limit * 0.98, 2)
        stop = broker.orders_of("stop")[-1]
        assert stop["stop_adjust_trigger_price"] == round(limit + 0.5 * r, 2)
        assert _covers_costs(stop["stop_adjust_stop_price"], limit, 1, 10)
        assert stop["stop_adjust_trailing_amount"] == round(1.0 * r, 2)
        assert not broker.orders_of("limit", "SELL")  # no take-profit
        pos = algo.active_positions["ABC"]
        assert pos.native and pos.tp_id is None and pos.tp_remaining == 0

        broker.positions["ABC"]["marketPrice"] = round(limit + 0.6 * r, 2)
        await algo.monitor_positions()
        assert pos.trailing_placed and pos.shares == 10 and not pos.scaled_out
        assert not broker.orders_of("limit", "SELL")
        await algo.backend.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "end, listed, held_now, expected",
    [
        (None, None, 7, "done"),  # IB confirmed the cancel
        (("Filled", 7), None, 0, "filled"),  # the stop filled before the cancel landed
        (("Cancelled", 3), None, 4, "filled"),  # part filled, rest cancelled
        (("PendingCancel", 0), None, 7, "unknown"),  # never confirmed: still working
        ("unlisted", [], 7, "done"),  # unknown to the backend, gone, the position as it was
        ("unlisted", [], 0, "unknown"),  # gone, and so is the position: it may have filled
        ("unlisted", [{"orderId": 50}], 7, "unknown"),  # still listed: still working
    ],
)
def test_cancel_confirmed_says_how_the_order_ended(
    broker, monkeypatch, end, listed, held_now, expected
):
    """The backend answers a cancel when it is sent, before IB confirms it: a stop replaced on that
    answer could trade beside the old one, or be placed after the old one filled (a break-even
    SELL stop on a flat account opens a short)."""
    from utils import client as client_mod
    from utils.client import BackendClient

    monkeypatch.setattr(client_mod, "CANCEL_CONFIRM_SECONDS", 0.05)
    monkeypatch.setattr(client_mod, "CANCEL_POLL_SECONDS", 0.01)
    backend = BackendClient(log=lambda m: None)
    backend.http = broker.client()
    if end != "unlisted":
        broker.orders.append({"orderId": 50, "_kind": "stop", "symbol": "ABC"})
        if end:
            broker.cancel_ends[50] = end
    broker.open_orders = listed or []
    if held_now:
        broker.positions["ABC"] = {"symbol": "ABC", "position": held_now}

    async def run():
        try:
            return await backend.cancel_confirmed(50, "ABC", 7)
        finally:
            await backend.aclose()

    assert asyncio.run(run()) == expected
    assert 50 in broker.cancelled


def test_orb_never_ratchets_onto_a_stop_that_filled_or_is_still_cancelling(broker, monkeypatch):
    import opening_range_breakout_algo as orb

    from utils import client as client_mod

    monkeypatch.setattr(client_mod, "CANCEL_CONFIRM_SECONDS", 0.05)
    monkeypatch.setattr(client_mod, "CANCEL_POLL_SECONDS", 0.01)
    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()
    broker.quotes["ABC"] = {"symbol": "ABC", "bid": 103.0, "ask": 103.02, "last": 103.01}
    broker.positions["ABC"] = {"symbol": "ABC", "position": 10, "marketPrice": 103.0}

    async def ratchet(end):
        broker.orders.append({"orderId": 61, "_kind": "stop", "symbol": "ABC"})
        broker.cancel_ends[61] = end
        pos = orb.ActivePosition(
            symbol="ABC", shares=10, entry_price=100.0, stop_price=99.0, entry_time=FAKE_NOW,
            last_market_price=103.0, hard_stop_id=61,
        )  # fmt: skip
        before = len(broker.orders_of("stop"))
        await algo._ratchet_to_breakeven(pos, 1.5)
        return pos, len(broker.orders_of("stop")) - before

    async def run():
        for end in (("Filled", 10), ("PendingCancel", 0)):
            pos, placed = await ratchet(end)
            assert placed == 0 and pos.hard_stop_id == 61 and not pos.breakeven_moved
        broker.cancel_ends.clear()
        pos, placed = await ratchet(None)  # confirmed: the break-even stop replaces it
        assert placed == 1 and pos.breakeven_moved and pos.hard_stop_id != 61
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_never_graduates_onto_a_stop_still_cancelling(broker, monkeypatch):
    import top_trade_rate_algo as tt

    from utils import client as client_mod

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits without the ladder graduate here
    monkeypatch.setattr(client_mod, "CANCEL_CONFIRM_SECONDS", 0.05)
    monkeypatch.setattr(client_mod, "CANCEL_POLL_SECONDS", 0.01)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    broker.orders.append({"orderId": 50, "_kind": "stop", "symbol": "ABC"})
    broker.cancel_ends[50] = ("PendingCancel", 0)

    async def run():
        pos = tt.ActivePosition(
            symbol="ABC", shares=7, entry_price=100.0,
            entry_time=FAKE_NOW - timedelta(minutes=10), last_market_price=100.0, hard_stop_id=50,
        )  # fmt: skip
        algo.active_positions["ABC"] = pos
        broker.positions["ABC"] = {"symbol": "ABC", "position": 7, "marketPrice": 101.6}
        await algo.monitor_positions()
        assert 50 in broker.cancelled and pos.hard_stop_id == 50
        assert not pos.trailing_placed and broker.orders_of("trailing-stop") == []
        broker.cancel_ends.clear()  # confirmed on the next pass: now it graduates
        await algo.monitor_positions()
        assert pos.trailing_placed and pos.hard_stop_id is None
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_ladder_never_moves_a_stop_still_cancelling(broker, monkeypatch):
    """The X5 ladder's stop move waits for IB to confirm the old stop's cancel: a new stop
    beside one still working would over-close."""
    import top_trade_rate_algo as tt

    from utils import client as client_mod

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(tt, "EXIT_LADDER", True)
    monkeypatch.setattr(client_mod, "CANCEL_CONFIRM_SECONDS", 0.05)
    monkeypatch.setattr(client_mod, "CANCEL_POLL_SECONDS", 0.01)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    broker.orders.append({"orderId": 50, "_kind": "stop", "symbol": "ABC"})
    broker.cancel_ends[50] = ("PendingCancel", 0)

    async def run():
        pos = tt.ActivePosition(
            symbol="ABC", shares=7, entry_price=100.0,
            entry_time=FAKE_NOW - timedelta(minutes=10), last_market_price=100.0, hard_stop_id=50,
        )  # fmt: skip
        algo.active_positions["ABC"] = pos
        broker.positions["ABC"] = {"symbol": "ABC", "position": 7, "marketPrice": 101.6}
        await algo.monitor_positions()
        assert 50 in broker.cancelled and pos.hard_stop_id == 50 and not pos.stop_at
        assert broker.orders_of("stop") == [o for o in broker.orders if o.get("orderId") == 50]
        broker.cancel_ends.clear()  # confirmed on the next pass: now the ladder moves it
        await algo.monitor_positions()
        assert pos.stop_at > pos.stop_level() and pos.hard_stop_id not in (None, 50)
        await algo.backend.aclose()

    asyncio.run(run())


@pytest.mark.usefixtures("scale_out")
def test_top_trade_rate_take_profit_fill_means_the_stop_trails(broker, monkeypatch):
    """The take-profit rests at the stop's adjust trigger, so its fill proves
    IB has turned the stop into a trail — even when the polled portfolio
    price (slow) never showed the trigger."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(tt, "NATIVE_EXITS", True)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    broker.quotes["ABC"] = {
        "symbol": "ABC",
        "bid": 49.99,
        "ask": 50.0,
        "last": 50.0,
        "spread_pct": 0.0002,
    }

    async def run():
        assert await algo._open_position("ABC", 10, 50.0, 0.02)
        pos = algo.active_positions["ABC"]
        stop_id = pos.hard_stop_id
        # The take-profit filled between polls; the price seen is back at entry.
        broker.positions["ABC"].update(position=5, marketPrice=50.0)
        await algo.monitor_positions()
        assert pos.shares == 5 and pos.scaled_out
        assert pos.trailing_placed and pos.trailing_id == stop_id
        assert pos.high_price >= pos.tp_price
        await algo.monitor_positions()
        assert "ABC" in algo.active_positions, "runner was closed"
        assert stop_id not in broker.cancelled
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_skips_take_profit_without_oca_group(broker, monkeypatch):
    """If TWS reports no OCA group for the stop, a take-profit couldn't shrink
    it (a fill would leave a full-size stop: over-sell), so none is placed."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(tt, "NATIVE_EXITS", True)
    monkeypatch.setattr(asyncio, "sleep", lambda *_: _noop())
    broker.report_oca = False
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    broker.quotes["ABC"] = {
        "symbol": "ABC",
        "bid": 49.99,
        "ask": 50.0,
        "last": 50.0,
        "spread_pct": 0.0002,
    }

    async def run():
        assert await algo._open_position("ABC", 10, 50.0, 0.02)
        pos = algo.active_positions["ABC"]
        assert pos.native and pos.tp_id is None and pos.tp_remaining == 0
        assert not broker.orders_of("limit", "SELL")
        await algo.backend.aclose()

    asyncio.run(run())


async def _noop():
    return None


def test_top_trade_rate_native_cleanup_cancels_take_profit(broker, monkeypatch):
    """Anything the software does itself (widening early, a close such as the
    flip exit) first cancels a still-resting take-profit, so it can never
    over-sell."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()

    async def run():
        # A flip close below the trigger, with the take-profit still resting.
        stale = tt.ActivePosition(
            "OLD",
            10,
            50.0,
            FAKE_NOW - timedelta(minutes=50),
            stop_pct=0.02,
            hard_stop_id=70,
            native=True,
            tp_id=71,
            tp_price=50.5,
            tp_remaining=5,
            adjust_trigger=50.5,
        )
        algo.active_positions["OLD"] = stale
        broker.positions["OLD"] = {"symbol": "OLD", "position": 10, "marketPrice": 50.05}
        await algo._exit_on_flip("OLD", -0.6, 1.0)
        assert {70, 71} <= set(broker.cancelled)
        assert "OLD" not in algo.active_positions and "OLD" not in broker.positions

        # Gapped past the take-profit to a wider trail tier: cancel it first.
        gap = tt.ActivePosition(
            "GAP",
            10,
            50.0,
            FAKE_NOW,
            stop_pct=0.02,
            trailing_id=80,
            trailing_placed=True,
            breakeven_moved=True,
            trail_pct=1.32,
            native=True,
            tp_id=81,
            tp_price=50.5,
            tp_remaining=5,
            adjust_trigger=50.5,
        )
        algo.active_positions["GAP"] = gap
        broker.positions["GAP"] = {"symbol": "GAP", "position": 10, "marketPrice": 52.5}
        await algo.monitor_positions()
        assert broker.cancelled.index(81) < broker.cancelled.index(80)
        assert broker.orders_of("trailing-stop")[-1]["quantity"] == 10
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_restart_adopts_broker_take_profit(broker, monkeypatch):
    """After a restart, a position with a resting broker take-profit stays
    broker-managed: the software ladder must not sell the same half again."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    broker.positions["ABC"] = {
        "symbol": "ABC",
        "position": 10,
        "avgCost": 50.0,
        "marketPrice": 50.6,
    }
    broker.open_orders = [
        {
            "orderId": 90,
            "symbol": "ABC",
            "action": "SELL",
            "orderType": "STP",
            "quantity": 10,
            "orderRef": "algo:top_trade_rate",
        },
        {
            "orderRef": "algo:top_trade_rate",
            "orderId": 91,
            "symbol": "ABC",
            "action": "SELL",
            "orderType": "LMT",
            "quantity": 5,
            "remaining": 5,
            "limitPrice": 50.75,
        },
    ]

    algo.backend.ledger.add("ABC", 10)  # opened by a previous run of this algo

    async def run():
        await algo._reconcile_existing_positions()
        pos = algo.active_positions["ABC"]
        assert pos.native and pos.tp_id == 91 and pos.hard_stop_id == 90
        assert pos.adjust_trigger == 50.75 and pos.tp_remaining == 5
        await algo.monitor_positions()  # +1.2% > 0.5x the 1.5% default stop
        assert not broker.orders_of("limit", "SELL"), "software banked a half the broker owns"
        await algo.backend.aclose()

    asyncio.run(run())


def _ttr_exec(symbol, ref, pnl, when=FAKE_NOW):
    return {"symbol": symbol, "orderRef": ref, "realizedPNL": pnl, "time": _utc(when)}


def test_top_trade_rate_realized_today_counts_its_own_symbols(broker, monkeypatch):
    """Its own fills and manual closes of its symbols count; unrelated manual
    trades, other algos' fills and earlier days don't."""
    tt, _ = _ttr_algo(broker, monkeypatch)
    execs = [
        _ttr_exec("ABC", tt.ORDER_REF, 0.0),  # entry, before its commission report:
        {**_ttr_exec("ABC", tt.ORDER_REF, None)},  # realizedPNL can still be None
        _ttr_exec("ABC", "manual:dashboard", -8.0),
        _ttr_exec("DEF", tt.ORDER_REF, -5.0),
        _ttr_exec("XYZ", "manual:dashboard", -100.0),
        _ttr_exec("ABC", "algo:orb", -50.0),
        _ttr_exec("ABC", tt.ORDER_REF, -70.0, when=FAKE_NOW - timedelta(days=1)),
    ]
    assert tt.realized_today(execs) == -13.0


def test_top_trade_rate_loss_limit_survives_a_restart(broker, monkeypatch):
    """A fresh run starts from today's fills: past the limit it buys nothing."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    _ttr_market(broker, ["AAA"])
    broker.executions = [_ttr_exec("ABC", tt.ORDER_REF, -32.66)]
    _ttr_book(broker, "AAA", 0.8)
    _ttr_signal(algo, ["AAA"])
    assert algo.daily_pnl == -32.66
    assert not broker.orders_of("limit", "BUY"), "bought past the daily loss limit"


def test_top_trade_rate_pauses_when_fills_are_unreadable(broker, monkeypatch):
    """No entries until the loss limit has been read once; later a failed read
    keeps the running total."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    _ttr_market(broker, ["AAA"])
    broker.executions = [_ttr_exec("ABC", tt.ORDER_REF, -1.0)]
    good = algo.backend.executions

    async def unreadable():
        return None

    async def run():
        monkeypatch.setattr(algo.backend, "executions", unreadable)
        _ttr_book(broker, "AAA", 0.8)
        await algo.refresh_watch(["AAA"])
        assert not algo.watching, "watching with an unknown daily P&L"
        assert not broker.orders_of("limit", "BUY"), "bought with an unknown daily P&L"

        monkeypatch.setattr(algo.backend, "executions", good)
        assert await algo._load_daily_pnl() and algo.daily_pnl == -1.0

        monkeypatch.setattr(algo.backend, "executions", unreadable)
        algo.daily_pnl = -2.0
        assert await algo._load_daily_pnl() and algo.daily_pnl == -2.0
        await algo.backend.aclose()

    asyncio.run(run())


@pytest.mark.usefixtures("scale_out")
def test_top_trade_rate_scales_out_only_when_it_pays(broker, monkeypatch):
    import top_trade_rate_algo as tt

    assert tt.scale_out_qty(1, 5.0) == 0  # can't be split
    assert tt.scale_out_qty(10, 0.19) == 0  # 5 x 0.19 < the $1 fee
    assert tt.scale_out_qty(10, 0.20) == 5
    _, _, tp_qty, _ = tt.TopTradeRateAlgo._native_exits(10, 100.0, 99.6)  # +0.20/share
    assert tp_qty == 5
    # +0.15/share would not cover the costs (break-even 100.23), so IB's
    # trail starts past them, and a half there pays its fee.
    exits, _, tp_qty, trigger = tt.TopTradeRateAlgo._native_exits(10, 100.0, 99.7)
    assert trigger > exits["stop_adjust_stop_price"] and _covers_costs(
        exits["stop_adjust_stop_price"], 100.0, 1, 10
    )
    assert tp_qty == 5


def test_top_trade_rate_shorts_convert_at_the_all_cost_line(monkeypatch):
    """XS1: a short's adjustable stop converts to the trail a tick past the all-cost break-even
    line, not at +0.5 R; its take-profit price stays at +0.5 R; longs are unchanged, and
    TTR_SHORT_BE_AT_COST=0 gives shorts the long rule back."""
    import top_trade_rate_algo as tt

    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder (XS1's scope)
    # short 100 shares at 50.00, stop 50.50 (R = 0.50): the +0.5 R arm is 49.75
    exits, tp_price, _, trigger = tt.TopTradeRateAlgo._native_exits(100, 50.0, 50.5, side=-1)
    start = exits["stop_adjust_stop_price"]
    assert 49.75 < start < 50.0 and _covers_costs(start, 50.0, -1, 100)
    assert trigger == exits["stop_adjust_trigger_price"] == round(start - 0.01, 2)
    assert tp_price == 49.75
    long_exits, _, _, long_trigger = tt.TopTradeRateAlgo._native_exits(100, 50.0, 49.5)
    assert long_trigger == long_exits["stop_adjust_trigger_price"] == 50.25
    monkeypatch.setattr(tt, "SHORT_BE_AT_COST", False)
    _, _, _, shipped = tt.TopTradeRateAlgo._native_exits(100, 50.0, 50.5, side=-1)
    assert shipped == 49.75


def test_top_trade_rate_no_entries_just_before_a_session_change(broker, monkeypatch):
    """Inside an RTH+EXT block the 16:00 change still blocks entries near it."""
    tt, algo = _ttr_algo(broker, monkeypatch, now=FAKE_NOW.replace(hour=15, minute=54))
    monkeypatch.setattr(tt, "SESSIONS", frozenset({"RTH", "EXT"}))
    assert algo._entries_allowed()[0]
    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW.replace(hour=15, minute=55))
    allowed, why = algo._entries_allowed()
    assert not allowed and "session change" in why


def test_top_trade_rate_journal_flags_match_what_happened(broker, monkeypatch):
    """A 1-share position that rode the software trail: trailed, not scaled out."""
    tt, algo, rows = _ttr_journal_algo(broker, monkeypatch)
    pos = tt.ActivePosition("ABC", 1, 100.0, FAKE_NOW - timedelta(minutes=5), stop_pct=0.02)
    pos.initial_shares = 1
    broker.quotes["ABC"] = {"symbol": "ABC", "bid": 101.5, "ask": 101.6, "last": 101.5}

    async def run():
        await algo._manage_soft(pos, "EXT", 1)
        assert pos.scale_skipped and not pos.scaled_out
        pos.exit_at = FAKE_NOW
        await algo._journal(pos, "soft-trail", 101.0, 1.0, 1.0)
        await algo.backend.aclose()

    asyncio.run(run())
    (row,) = rows
    assert row["trailed"] is True and row["scaled_out"] is False


# --- top trade rate: entries from book imbalance ---


def test_book_imbalance_weights_levels_and_merges_prices():
    from utils.indicators import book_imbalance

    def side(*rows):
        return [{"price": p, "size": q} for p, q in rows]

    assert book_imbalance(side((10.0, 300)), side((10.1, 100))) == 0.5
    assert book_imbalance(side((10.0, 100)), side((10.1, 300))) == -0.5
    # The touch outweighs deeper levels: 100 + 0.6 x 100 bids vs 100 asks.
    assert book_imbalance(side((10.0, 100), (9.9, 100)), side((10.1, 100))) == 60 / 260
    # SMART depth lists a price once per exchange: that's one level, not two.
    merged = book_imbalance(side((10.0, 100), (10.0, 100)), side((10.1, 100)))
    assert merged == 100 / 300
    # Unsorted rows still use the best prices first; only ``levels`` of them count.
    assert book_imbalance(side((9.9, 100), (10.0, 300)), side((10.1, 300)), levels=1) == 0.0
    # Nothing to read: empty, one-sided, locked or crossed.
    assert book_imbalance([], side((10.1, 100))) is None
    assert book_imbalance(side((10.0, 100)), []) is None
    assert book_imbalance(side((10.1, 100)), side((10.1, 100))) is None
    assert book_imbalance(side((10.2, 100)), side((10.1, 100))) is None


def _validate_bracket(broker):
    """Sent brackets must pass the real API model: the mock accepts anything."""
    from app.models.order_models import BracketOrderRequest

    for request in broker.requests:
        if request.url.path == "/orders/bracket":
            BracketOrderRequest(**json.loads(request.content))


def test_top_trade_rate_goes_long_on_bid_pressure(broker, monkeypatch):
    tt, algo = _ttr_algo(broker, monkeypatch)
    _ttr_market(broker, ["AAA"])
    _ttr_book(broker, "AAA", 0.8)
    _ttr_signal(algo, ["AAA"])
    _validate_bracket(broker)
    pos = algo.active_positions["AAA"]
    assert pos.side == 1 and pos.exit_action == "SELL"
    entry = broker.orders_of("limit", "BUY")[-1]
    assert entry["limit_price"] == round(broker.quotes["AAA"]["ask"] * (1 + tt.QUOTE_BUFFER_PCT), 2)
    stop = broker.orders_of("stop", "SELL")[-1]
    assert stop["stop_price"] < entry["limit_price"] < stop["stop_adjust_trigger_price"]
    assert pos.features["imbalance"] == 0.8 and pos.features["imbalance_last"] == 0.8
    assert "AAA" not in algo.watching


@pytest.mark.usefixtures("scale_out")
def test_top_trade_rate_goes_short_on_ask_pressure(broker, monkeypatch):
    """The mirror image: sells at the bid, with the stop above and the broker
    exits below, and the take-profit buys back half."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "SHORTS", True)
    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder (XS1's scope)
    _ttr_market(broker, ["AAA"])
    _ttr_book(broker, "AAA", -0.8)
    broker.ssr["AAA"] = False  # not under Rule 201 (TTR_SKIP_SSR_SHORTS)
    _ttr_signal(algo, ["AAA"])
    _validate_bracket(broker)
    pos = algo.active_positions["AAA"]
    assert pos.side == -1 and pos.exit_action == "BUY"
    assert broker.positions["AAA"]["position"] == -pos.shares
    entry = broker.orders_of("limit", "SELL")[-1]
    assert entry["limit_price"] == round(broker.quotes["AAA"]["bid"] * (1 - tt.QUOTE_BUFFER_PCT), 2)
    stop = broker.orders_of("stop", "BUY")[-1]
    assert stop["stop_price"] == round(entry["limit_price"] * (1 + pos.stop_pct), 2)
    assert stop["stop_adjust_trigger_price"] < entry["limit_price"]
    assert _covers_costs(stop["stop_adjust_stop_price"], entry["limit_price"], -1, pos.shares)
    # XS1: the short converts a tick past the all-cost line; the take-profit stays at +0.5 R
    assert stop["stop_adjust_trigger_price"] == round(stop["stop_adjust_stop_price"] - 0.01, 2)
    r = stop["stop_price"] - entry["limit_price"]
    tp = broker.orders_of("limit", "BUY")[-1]
    assert tp["limit_price"] == round(entry["limit_price"] - tt.BREAKEVEN_FRACTION * r, 2)
    assert (tp["quantity"], tp["oca_group"]) == (pos.shares // 2, stop["_oca_group"])
    assert algo.backend.ledger.shares("AAA") == -pos.shares


@pytest.mark.parametrize(
    "reads",
    [
        [0.0, 0.0, 0.0, 0.0, 0.9],  # one flicker, not a lean
        [0.9, 0.9, 0.9, 0.9, 0.0],  # the lean has gone
        [0.4, 0.4, 0.4, 0.4, 0.4],  # never hard enough
        [0.9, -0.9, -0.9, 0.9, 0.9],  # no persistence
        [-0.9, -0.9, -0.9, -0.9, 0.9],  # last read disagrees
    ],
)
def test_top_trade_rate_needs_a_lasting_hard_lean(broker, monkeypatch, reads):
    _, algo = _ttr_algo(broker, monkeypatch)
    _ttr_market(broker, ["AAA"])

    async def run():
        await algo.refresh_watch(["AAA"])
        for lean in reads:
            _ttr_book(broker, "AAA", lean)
            await algo.poll_depth()
        await algo.backend.aclose()

    asyncio.run(run())
    assert not algo.active_positions and not broker.orders


def test_top_trade_rate_window_is_consecutive_reads(broker, monkeypatch):
    """A failed book read restarts the window, and says so only once in a while."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    _ttr_market(broker, ["AAA"])
    _ttr_book(broker, "AAA", 0.8)
    lines = []
    monkeypatch.setattr(tt, "log", lines.append)
    calls = []
    monkeypatch.setattr(algo.backend, "log", calls.append)

    async def run():
        await algo.refresh_watch(["AAA"])
        for _ in range(tt.IMBALANCE_WINDOW - 1):
            await algo.poll_depth()
        book = broker.depth.pop("AAA")
        for _ in range(tt.DEPTH_FAIL_LOG_AFTER + 2):
            await algo.poll_depth()
        assert not algo.watching["AAA"].samples and not broker.orders
        assert sum("no usable depth" in line for line in lines) == 1
        assert not [c for c in calls if "/market/depth" in c], "a failed poll logged every second"
        broker.depth["AAA"] = book
        await algo.poll_depth()
        assert not broker.orders, "entered on a window with a gap in it"
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_rotates_within_ibs_depth_line_limit(broker, monkeypatch):
    """IB allows few depth lines: never more than DEPTH_LINES at once, every
    scanner symbol gets a turn, and the watch needs no market-data lines."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    scan = [f"S{i}" for i in range(7)]
    _ttr_market(broker, scan)

    async def run():
        seen = []
        for tick in range(3):
            monkeypatch.setattr(tt.clock, "monotonic", lambda t=tick: 1000.0 + t)
            await algo.refresh_watch(scan)
            assert len(algo.watching) == tt.DEPTH_LINES == 3
            seen.append(list(algo.watching))
            await algo.poll_depth()
        await algo.backend.aclose()
        return seen

    seen = asyncio.run(run())
    assert seen[0] == ["S0", "S1", "S2"]  # scanner rank first
    assert seen[1] == ["S3", "S4", "S5"]
    assert seen[2][0] == "S6"
    paths = [r.url.path for r in broker.requests]
    assert not [p for p in paths if p.startswith(("/market/price/", "/market/quote/"))]


def test_top_trade_rate_keeps_the_window_of_a_symbol_still_watched(broker, monkeypatch):
    _, algo = _ttr_algo(broker, monkeypatch)
    _ttr_market(broker, ["AAA"])

    async def run():
        await algo.refresh_watch(["AAA"])
        await algo.poll_depth()
        await algo.refresh_watch(["AAA"])
        assert len(algo.watching["AAA"].samples) == 1
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_universe_guards(broker, monkeypatch):
    """OTC listings and sub-$2 names are never watched; ETFs are watched like
    any stock; held and cooling-down symbols wait."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "DEPTH_LINES", 10)
    scan = ["ETF", "OTCY", "PENY", "COOL", "HELD", "GOOD"]
    _ttr_market(broker, scan)
    broker.contracts.update(
        {
            "ETF": {"symbol": "ETF", "stockType": "ETF"},
            "OTCY": {"symbol": "OTCY", "stockType": "ADR", "primaryExchange": "PINK"},
        }
    )
    broker.history["PENY"] = _zigzag(1.5)
    broker.positions["HELD"] = {"symbol": "HELD", "position": 5, "marketPrice": 50.0}
    algo._back_off("COOL", 10)

    async def run():
        await algo.refresh_watch(scan)
        await algo.backend.aclose()

    asyncio.run(run())
    assert set(algo.watching) == {"ETF", "GOOD"}


def test_top_trade_rate_ignores_sell_signals_by_default(broker, monkeypatch):
    """TTR_SHORTS off (the default): ask pressure sends no order, writes no signal and leaves the
    watch as it was, so the same symbol is still bought when its book turns to the bid."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    assert tt.SHORTS is False
    signals = []
    monkeypatch.setattr(algo, "_log_turn", lambda *row: signals.append(row))
    _ttr_market(broker, ["AAA"])
    _ttr_book(broker, "AAA", -0.8)
    broker.ssr["AAA"] = False  # Rule 201 isn't what stops it

    async def run():
        await algo.refresh_watch(["AAA"])
        algo.watching["AAA"].calm = True
        for _ in range(2 * tt.IMBALANCE_WINDOW):
            await algo.poll_depth()
        assert not broker.orders and not algo.active_positions
        assert not [s for s in signals if "signal" in s]
        assert "AAA" in algo.watching and not algo._in_cooldown("AAA")
        _ttr_book(broker, "AAA", 0.8)
        for _ in range(tt.IMBALANCE_WINDOW):
            await algo.poll_depth()
        assert algo.active_positions["AAA"].side == 1
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_short_only_in_rth(broker, monkeypatch):
    """Outside RTH a short signal does nothing; a long one still enters there."""
    tt, algo = _ttr_algo(broker, monkeypatch, now=FAKE_NOW.replace(hour=17))
    monkeypatch.setattr(tt, "SHORTS", True)
    monkeypatch.setattr(tt, "SESSIONS", frozenset({"EXT"}))
    _ttr_market(broker, ["AAA"])
    _ttr_book(broker, "AAA", -0.8)

    async def run():
        await algo.refresh_watch(["AAA"])
        for _ in range(tt.IMBALANCE_WINDOW):
            await algo.poll_depth()
        assert not broker.orders, "shorted outside RTH"
        assert not await algo._open_position("AAA", 10, 50.0, 0.02, side=-1)
        _ttr_book(broker, "AAA", 0.8)
        for _ in range(tt.IMBALANCE_WINDOW):
            await algo.poll_depth()
        assert algo.active_positions["AAA"].side == 1 and algo.active_positions["AAA"].soft
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_signal_rechecks_the_guards(broker, monkeypatch):
    """A scan may be a minute old when the signal comes: re-check before entry."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    _ttr_market(broker, ["AAA"])
    _ttr_book(broker, "AAA", 0.8)

    async def run():
        await algo.refresh_watch(["AAA"])
        algo.daily_pnl = tt.DAILY_LOSS_LIMIT
        for _ in range(tt.IMBALANCE_WINDOW):
            await algo.poll_depth()
        assert not broker.orders, "entered past the daily loss limit"

        algo.daily_pnl = 0.0
        broker.positions["AAA"] = {"symbol": "AAA", "position": 5, "marketPrice": 50.0}
        for _ in range(tt.IMBALANCE_WINDOW):
            await algo.poll_depth()
        assert not broker.orders, "added to a position held elsewhere"
        assert "AAA" not in algo.watching
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_loss_limit_is_for_live_accounts_only(broker, monkeypatch):
    """Past the daily loss limit a live (or unknown) account stops entering; a
    paper account keeps going. There is no cap on open positions."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    for i in range(8):
        algo.active_positions[f"H{i}"] = tt.ActivePosition(f"H{i}", 1, 10.0, FAKE_NOW)

    async def run():
        broker.mode = "live_trading"
        algo.daily_pnl = tt.DAILY_LOSS_LIMIT - 1
        assert await algo._entry_blocker()
        broker.mode, algo._paper = "paper_trading", None
        assert await algo._entry_blocker() is None
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_unfilled_or_wide_entry_backs_off(broker, monkeypatch):
    """No chasing: either way the symbol stops being watched for a while, and
    the other watched symbols start a fresh window."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "SHORTS", True)
    _ttr_market(broker, ["WIDE", "DRY"])
    _ttr_book(broker, "WIDE", 0.9)
    _ttr_book(broker, "DRY", -0.8)
    broker.ssr["DRY"] = False  # not under Rule 201 (TTR_SKIP_SSR_SHORTS)
    broker.quotes["WIDE"]["spread_pct"] = 0.02
    broker.fill_all = False

    async def run():
        await algo.refresh_watch(["WIDE", "DRY"])
        for _ in range(tt.IMBALANCE_WINDOW):
            await algo.poll_depth()
        assert algo._in_cooldown("WIDE") and "WIDE" not in algo.watching  # strongest first
        assert not broker.orders, "paid through a wide spread"
        assert not algo.watching["DRY"].samples, "window went stale during the entry"

        for _ in range(tt.IMBALANCE_WINDOW):
            await algo.poll_depth()
        assert broker.orders_of("limit", "SELL"), "the short was tried"
        assert algo._in_cooldown("DRY") and not algo.watching and not algo.active_positions
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_skips_entries_fees_would_eat(broker, monkeypatch):
    tt, algo = _ttr_algo(broker, monkeypatch)
    _ttr_market(broker, ["AAA"])
    _ttr_book(broker, "AAA", 0.8)
    monkeypatch.setattr(tt, "MAX_FEE_RISK", 0.01)
    _ttr_signal(algo, ["AAA"])
    assert not algo.watching and not broker.orders


def _ttr_short(tt, **kw):
    return tt.ActivePosition(
        **{
            "symbol": "ABC",
            "side": -1,
            "shares": 10,
            "entry_price": 50.0,
            "entry_time": FAKE_NOW - timedelta(minutes=1),
            "stop_pct": 0.02,
            "last_market_price": 50.0,
            **kw,
        }
    )


@pytest.mark.usefixtures("scale_out")
def test_top_trade_rate_short_native_exit_lifecycle(broker, monkeypatch):
    """Broker take-profit books a gain as price falls, the trigger is read from
    the low, and the trail is replaced with a BUY trail."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder
    pos = _ttr_short(
        tt, native=True, hard_stop_id=7, tp_id=8, tp_price=49.5, tp_remaining=5, adjust_trigger=49.5
    )
    algo.active_positions["ABC"] = pos
    broker.positions["ABC"] = {"symbol": "ABC", "position": -5, "marketPrice": 49.4}

    async def run():
        await algo.monitor_positions()
        assert pos.shares == 5 and pos.scaled_out and pos.tp_id is None
        assert pos.booked_pnl == 2.5 and algo.daily_pnl == 2.5
        assert pos.trailing_placed and pos.trailing_id == 7

        broker.positions["ABC"]["marketPrice"] = 47.7  # +2.3R
        await algo.monitor_positions()
        widened = broker.orders_of("trailing-stop")[-1]
        assert widened["action"] == "BUY" and widened["quantity"] == 5
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_short_time_stop_closes_a_short_that_never_got_going(broker, monkeypatch):
    """ST10 (paper 11-24/25: 1 short in 28 won; the lean has no direction past
    ~10 min): with TTR_SHORT_TIME_STOP a short past it that never reached the
    break-even arm is closed; one younger, one that reached it, and longs ride."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder
    monkeypatch.setattr(tt, "SHORT_TIME_STOP", 600)
    old = FAKE_NOW - timedelta(minutes=11)
    stale = _ttr_short(tt, entry_time=old, native=True, hard_stop_id=7, adjust_trigger=49.5)
    young = _ttr_short(tt, symbol="YNG", native=True, hard_stop_id=8, adjust_trigger=49.5)
    # reached +0.4% = less than the +1% arm (0.5 x 2%): still closed
    near = _ttr_short(
        tt,
        symbol="NEAR",
        entry_time=old,
        native=True,
        hard_stop_id=9,
        adjust_trigger=49.5,
        low_price=49.8,
    )
    ran = _ttr_short(
        tt,
        symbol="RAN",
        entry_time=old,
        native=True,
        hard_stop_id=10,
        adjust_trigger=49.5,
        low_price=49.5,
    )
    long_ = _ttr_short(
        tt, symbol="LNG", side=1, entry_time=old, native=True, hard_stop_id=11, adjust_trigger=50.5
    )
    for p in (stale, young, near, ran, long_):
        algo.active_positions[p.symbol] = p
        broker.positions[p.symbol] = {
            "symbol": p.symbol,
            "position": p.side * 10,
            "marketPrice": 50.1,
        }

    async def run():
        await algo.monitor_positions()
        await algo.backend.aclose()

    asyncio.run(run())
    assert set(algo.active_positions) == {"YNG", "RAN", "LNG"}
    assert 7 in broker.cancelled and 9 in broker.cancelled  # stops cancelled before the close
    assert "ABC" not in broker.positions and "NEAR" not in broker.positions
    assert {8, 10, 11}.isdisjoint(broker.cancelled)


def test_top_trade_rate_short_time_stop_defaults_on_and_zero_turns_it_off(broker, monkeypatch):
    tt, algo = _ttr_algo(broker, monkeypatch)
    assert tt.SHORT_TIME_STOP == 600  # the default since 11-27 (back to 0 if ST10 fails)
    monkeypatch.setattr(tt, "SHORT_TIME_STOP", 0)
    pos = _ttr_short(
        tt,
        entry_time=FAKE_NOW - timedelta(hours=1),
        native=True,
        hard_stop_id=7,
        adjust_trigger=49.5,
    )
    algo.active_positions["ABC"] = pos
    broker.positions["ABC"] = {"symbol": "ABC", "position": -10, "marketPrice": 50.1}

    async def run():
        await algo.monitor_positions()
        await algo.backend.aclose()

    asyncio.run(run())
    assert "ABC" in algo.active_positions and not broker.cancelled


def test_top_trade_rate_short_price_rise_does_not_trigger(broker, monkeypatch):
    """A long's profit trigger is a short's loss: nothing may fire on the way up."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    pos = _ttr_short(tt, native=True, hard_stop_id=7, adjust_trigger=49.5)
    algo.active_positions["ABC"] = pos
    broker.positions["ABC"] = {"symbol": "ABC", "position": -10, "marketPrice": 50.6}

    async def run():
        await algo.monitor_positions()
        await algo.backend.aclose()

    asyncio.run(run())
    assert not pos.trailing_placed and pos.hard_stop_id == 7 and not broker.orders


@pytest.mark.usefixtures("scale_out")
def test_top_trade_rate_short_software_ladder(broker, monkeypatch):
    """Without broker exits: buy back half at the ask, breakeven BUY stop, then a
    BUY trail."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "EXIT_LADDER", False)  # the exits before the X5 ladder
    pos = _ttr_short(tt, hard_stop_id=7)
    algo.active_positions["ABC"] = pos
    broker.positions["ABC"] = {"symbol": "ABC", "position": -10, "marketPrice": 49.45}
    broker.quotes["ABC"] = {"symbol": "ABC", "bid": 49.44, "ask": 49.45, "last": 49.45}

    async def run():
        await algo.monitor_positions()
        buy = broker.orders_of("limit", "BUY")[-1]
        assert buy["quantity"] == 5
        assert buy["limit_price"] == round(49.45 * (1 + tt.QUOTE_BUFFER_PCT), 2)
        assert pos.shares == 5 and pos.scaled_out and pos.booked_pnl > 0
        stop = broker.orders_of("stop")[-1]
        assert stop["action"] == "BUY" and stop["stop_price"] == pos.breakeven_level()
        assert _covers_costs(stop["stop_price"], 50.0, -1, 5) and pos.breakeven_moved

        broker.positions["ABC"]["marketPrice"] = 48.9  # past +1R
        await algo.monitor_positions()
        trail = broker.orders_of("trailing-stop")[-1]
        assert trail["action"] == "BUY" and pos.trailing_placed
        await algo.backend.aclose()

    asyncio.run(run())
    assert pos.stop_level() == 51.0
    assert tt.TopTradeRateAlgo._protective_stop_price(pos) == pos.breakeven_level() < 50.0


@pytest.mark.usefixtures("scale_out")
def test_top_trade_rate_short_software_stop_outside_rth(broker, monkeypatch):
    """Outside RTH a short's stop watches the ask above, and ratchets down."""
    tt, algo = _ttr_algo(broker, monkeypatch, now=FAKE_NOW.replace(hour=17))
    pos = _ttr_short(tt, soft=True, soft_stop=51.0)
    algo.active_positions["ABC"] = pos

    async def run():
        # In profit past the trigger: half bought back, trail from the entry.
        broker.quotes["ABC"] = {"symbol": "ABC", "bid": 49.3, "ask": 49.3, "last": 49.3}
        await algo._manage_soft(pos, "EXT", 10)
        # The trail (low 49.30 + 0.66 x $1 R = 49.96) is capped at break-even
        # after all costs: 50 - 2 x $1 / 10 shares - 2 bp = 49.78.
        assert pos.soft_stop == 49.78
        assert broker.orders_of("limit", "BUY")[-1]["quantity"] == 5
        assert pos.shares == 5

        # A falling price never loosens it; the ask through it covers the rest.
        broker.quotes["ABC"].update(bid=49.5, ask=50.0)
        await algo._manage_soft(pos, "EXT", 5)
        assert pos.soft_stop == 49.78
        assert broker.orders_of("limit", "BUY")[-1]["quantity"] == 5
        assert "ABC" not in algo.active_positions
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_short_protection_hands_over_at_session_change(broker, monkeypatch):
    tt, algo = _ttr_algo(broker, monkeypatch)
    pos = _ttr_short(tt, hard_stop_id=7, trailing_placed=True, trailing_id=9, trail_pct=1.0)
    pos.low_price = 49.0
    assert algo._current_protection(pos) == round(49.0 * 1.01, 2)
    pos.low_price, pos.last_market_price = 49.9, 49.9  # past the entry, inside the costs
    assert algo._current_protection(pos) == 50.0  # never worse than the entry

    async def run():
        pos.soft, pos.soft_stop = True, 49.5
        await algo._harden(pos)
        stop = broker.orders_of("stop")[-1]
        assert (stop["action"], stop["stop_price"]) == ("BUY", 49.5)
        assert pos.breakeven_moved  # 49.50 is in a short's profit
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_short_journal_books_real_fills(broker, monkeypatch):
    tt, algo, rows = _ttr_journal_algo(broker, monkeypatch)
    pos = _ttr_short(
        tt, entry_price=100.0, stop_pct=0.01, entry_time=FAKE_NOW - timedelta(minutes=5)
    )
    pos.low_price, pos.high_price = 98.0, 100.5
    algo.active_positions["ABC"] = pos
    broker.executions = [
        {
            "symbol": "ABC",
            "side": "SLD",
            "shares": 10,
            "price": 100.0,
            "commission": 1.0,
            "time": _utc(FAKE_NOW - timedelta(minutes=5)),
        },
        {
            "symbol": "ABC",
            "side": "BOT",
            "shares": 10,
            "price": 99.0,
            "commission": 1.0,
            "orderRef": tt.ORDER_REF,
            "time": _utc(FAKE_NOW),
        },
    ]

    async def run():
        await algo._handle_exit("ABC", pos, "trail")
        await algo.backend.aclose()

    asyncio.run(run())
    (row,) = rows
    assert row["side"] == "short" and row["net_pnl"] == 8.0 and row["exit_price"] == 99.0
    assert row["mfe_r"] == 2.0 and row["mae_r"] == -0.5 and row["r_multiple"] == 0.8


def test_top_trade_rate_short_approx_pnl_without_fills(broker, monkeypatch):
    tt, algo, rows = _ttr_journal_algo(broker, monkeypatch)
    pos = _ttr_short(tt, last_market_price=49.0)
    algo.active_positions["ABC"] = pos

    async def run():
        await algo._handle_exit("ABC", pos, "stop")
        await algo.backend.aclose()

    asyncio.run(run())
    assert rows[0]["net_pnl"] == 10.0 and rows[0]["pnl_source"] == "approx"


def test_top_trade_rate_adopts_shorts_on_restart(broker, monkeypatch):
    """Its own short keeps its BUY stop; one without a stop gets it above."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    algo.backend.ledger.add("ABC", -10)
    algo.backend.ledger.add("DEF", -4)
    broker.positions.update(
        {
            "ABC": {"symbol": "ABC", "position": -10, "avgCost": 50.0, "marketPrice": 49.0},
            "DEF": {"symbol": "DEF", "position": -4, "avgCost": 20.0, "marketPrice": 20.0},
        }
    )
    broker.open_orders = [
        {
            "symbol": "ABC",
            "action": "BUY",
            "orderType": "STP",
            "orderId": 7,
            "auxPrice": 49.9,
            "orderRef": "algo:top_trade_rate",
        },
        {
            "orderRef": "algo:top_trade_rate",
            "symbol": "ABC",
            "action": "BUY",
            "orderType": "LMT",
            "orderId": 8,
            "limitPrice": 49.5,
            "remaining": 5,
        },
        {
            "symbol": "DEF",
            "action": "SELL",
            "orderType": "STP",
            "orderId": 9,
            "orderRef": "algo:top_trade_rate",
        },  # wrong side
    ]

    async def run():
        await algo._reconcile_existing_positions()
        await algo.backend.aclose()

    asyncio.run(run())
    abc, de = algo.active_positions["ABC"], algo.active_positions["DEF"]
    assert (abc.side, abc.shares, abc.hard_stop_id, abc.tp_id, abc.native) == (-1, 10, 7, 8, True)
    assert abc.stop_at == 49.9  # the exit ladder starts from the stop IB holds
    assert (de.side, de.shares) == (-1, 4)
    stop = broker.orders_of("stop")[-1]
    assert (stop["symbol"], stop["action"]) == ("DEF", "BUY")
    assert stop["stop_price"] == round(20.0 * (1 + tt.HARD_STOP_PCT), 2)


def test_top_trade_rate_flattens_shorts(broker, monkeypatch):
    tt, algo = _ttr_algo(broker, monkeypatch)
    pos = _ttr_short(tt, hard_stop_id=7)
    algo.active_positions["ABC"] = pos
    broker.positions["ABC"] = {"symbol": "ABC", "position": -10, "marketPrice": 50.0}

    async def run():
        await algo.flatten_owned()
        await algo.backend.aclose()

    asyncio.run(run())
    assert 7 in broker.cancelled and "ABC" not in broker.positions and not algo.active_positions


def test_top_trade_rate_saved_trade_without_a_side_is_a_long(broker, monkeypatch):
    """Open-trades file from before shorts existed."""
    from utils import run_logger

    tt, algo = _ttr_algo(broker, monkeypatch)
    algo.active_positions["ABC"] = _ttr_saved_trade(tt)
    algo._save_open_trades()
    path = algo._open_trades_path()
    with open(path) as f:
        saved = json.load(f)
    del saved["ABC"]["side"]
    run_logger.write_atomic(path, json.dumps(saved))
    assert algo._load_open_trades()["ABC"].side == 1


def test_enter_with_stop_short_partial_fill_buys_back_only_the_filled(broker):
    from utils import BackendClient

    broker.fill_qty = 4
    client = BackendClient(log=lambda m: None, owner="t")
    client.http = broker.client()

    async def run():
        result = await client.enter_with_stop("ABC", "SELL", 10, 20.0, 20.5)
        await client.aclose()
        return result

    result = asyncio.run(run())
    assert result["filled"] == 4 and broker.positions["ABC"]["position"] == -4
    stop = broker.orders_of("stop")[-1]
    assert (stop["action"], stop["quantity"], stop["stop_price"]) == ("BUY", 4, 20.5)
    assert client.ledger.shares("ABC") == -4


def test_journal_keeps_the_old_file_when_columns_change(tmp_path):
    # A fresh copy: conftest stubs out the journal so tests can't write to it.
    import importlib.util

    from utils import run_logger

    spec = importlib.util.spec_from_file_location("run_logger_copy", run_logger.__file__)
    journal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(journal)
    journal.LOG_DIR = str(tmp_path)

    journal.append_journal("x", {"a": 1, "b": 2})
    journal.append_journal("x", {"a": 3, "b": 4})
    journal.append_journal("x", {"a": 5, "c": 6})
    assert (tmp_path / "x_journal.csv").read_text().splitlines() == ["a,c", "5,6"]
    (old,) = tmp_path.glob("x_journal.csv.bak-*")
    assert old.read_text().splitlines() == ["a,b", "1,2", "3,4"]


def test_top_trade_rate_adopts_a_converted_adjustable_stop_as_its_trail(broker, monkeypatch):
    """IB reports an adjustable stop it has converted to a trail as "FIX PEGGED":
    that is the position's protection, so no second stop may be placed."""
    _tt, algo = _ttr_algo(broker, monkeypatch)
    algo.backend.ledger.add("ABC", -15)
    broker.positions["ABC"] = {
        "symbol": "ABC",
        "position": -15,
        "avgCost": 382.2,
        "marketPrice": 381.0,
    }
    broker.open_orders = [
        {
            "symbol": "ABC",
            "action": "BUY",
            "orderType": "FIX PEGGED",
            "orderId": 7,
            "orderRef": "algo:top_trade_rate",
        },
    ]

    async def run():
        await algo._reconcile_existing_positions()
        await algo.backend.aclose()

    asyncio.run(run())
    pos = algo.active_positions["ABC"]
    assert pos.trailing_id == 7 and pos.trailing_placed and pos.hard_stop_id is None
    assert broker.orders_of("stop") == []


def test_top_trade_rate_restart_reads_ibs_break_even_move_under_the_ladder(broker, monkeypatch):
    """After a restart the ladder knows where IB moves the adopted stop (the open order's
    triggerPrice / adjustedStopPrice): no take-profit exists under X5 to read it from."""
    _tt, algo = _ttr_algo(broker, monkeypatch)
    algo.backend.ledger.add("ABC", 100)
    broker.positions["ABC"] = {
        "symbol": "ABC",
        "position": 100,
        "avgCost": 50.0,
        "marketPrice": 50.1,
    }
    broker.open_orders = [
        {
            "symbol": "ABC", "action": "SELL", "orderType": "STP", "orderId": 7, "auxPrice": 49.0,
            "triggerPrice": 50.35, "adjustedStopPrice": 50.30, "adjustedOrderType": "STP",
            "orderRef": "algo:top_trade_rate",
        },
    ]  # fmt: skip

    async def run():
        await algo._reconcile_existing_positions()
        await algo.backend.aclose()

    asyncio.run(run())
    pos = algo.active_positions["ABC"]
    assert pos.hard_stop_id == 7 and pos.stop_at == 49.0
    assert (pos.adjust_trigger, pos.adjust_stop) == (50.35, 50.30)


def _flip_setup(broker, monkeypatch, book):
    tt, algo = _ttr_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "FLIP_EXIT", True)
    broker.positions["ABC"] = {
        "symbol": "ABC",
        "position": 100,
        "avgCost": 50.0,
        "marketPrice": 50.5,
    }
    broker.depth["ABC"] = book
    algo.active_positions["ABC"] = tt.ActivePosition(
        symbol="ABC",
        shares=100,
        entry_price=50.0,
        entry_time=FAKE_NOW,
        last_market_price=50.5,
        hard_stop_id=7,
    )

    async def run():
        algo.refresh_guard()
        for _ in range(tt.IMBALANCE_WINDOW):
            await algo.poll_guarded()
        await algo.backend.aclose()

    asyncio.run(run())
    return tt, algo


def test_top_trade_rate_flip_exit_closes_a_winner_when_the_book_turns(broker, monkeypatch):
    """A long in profit whose book leans hard to the ask is closed at once:
    its stop is cancelled first, then the position is flattened."""
    asks_heavy = {
        "bids": [{"price": 50.40, "size": 100}],
        "asks": [{"price": 50.42, "size": 900}],
    }
    _tt, algo = _flip_setup(broker, monkeypatch, asks_heavy)
    assert "ABC" not in algo.active_positions and "ABC" not in broker.positions
    assert 7 in broker.cancelled


def test_top_trade_rate_flip_exit_on_a_strong_lean(broker, monkeypatch):
    """A lean of -0.56 (over the flip's 0.5, under an entry's 0.6) closes a winner."""
    strong = {"bids": [{"price": 50.40, "size": 100}], "asks": [{"price": 50.42, "size": 350}]}
    tt, algo = _flip_setup(broker, monkeypatch, strong)
    assert tt.FLIP_IMBALANCE < 0.55 < tt.ENTER_IMBALANCE
    assert "ABC" not in algo.active_positions


def test_top_trade_rate_flip_exit_ignores_a_moderate_lean(broker, monkeypatch):
    """-0.33 is noise for the flip exit: the winner keeps riding."""
    slight = {"bids": [{"price": 50.40, "size": 100}], "asks": [{"price": 50.42, "size": 200}]}
    _tt, algo = _flip_setup(broker, monkeypatch, slight)
    assert "ABC" in algo.active_positions and broker.cancelled == []


def test_top_trade_rate_flip_exit_leaves_losers_and_friendly_books_alone(broker, monkeypatch):
    # The book turns, but closing at the 49.90 bid would lock in a loss: the stop decides.
    losing = {"bids": [{"price": 49.90, "size": 100}], "asks": [{"price": 49.92, "size": 900}]}
    _tt, algo = _flip_setup(broker, monkeypatch, losing)
    assert "ABC" in algo.active_positions and broker.cancelled == []


def test_top_trade_rate_flip_exit_holds_while_the_book_agrees(broker, monkeypatch):
    bids_heavy = {"bids": [{"price": 50.40, "size": 900}], "asks": [{"price": 50.42, "size": 100}]}
    _tt, algo = _flip_setup(broker, monkeypatch, bids_heavy)
    assert "ABC" in algo.active_positions and broker.cancelled == []


def test_top_trade_rate_guard_takes_depth_lines_from_the_scan(broker, monkeypatch):
    """Guarded positions use depth lines; off by default they use none."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    for symbol, price in (("AAA", 50.5), ("BBB", 49.0), ("CCC", 51.0)):
        algo.active_positions[symbol] = tt.ActivePosition(
            symbol=symbol,
            shares=10,
            entry_price=50.0,
            entry_time=FAKE_NOW - timedelta(minutes=10),
            last_market_price=price,
        )
    monkeypatch.setattr(tt, "FLIP_EXIT", False)
    algo.refresh_guard()
    assert algo.guarding == {}  # with the flip exit off, none
    monkeypatch.setattr(tt, "FLIP_EXIT", True)
    monkeypatch.setattr(tt, "FLIP_LINES", 2)
    algo.refresh_guard()
    assert set(algo.guarding) == {"AAA", "CCC"}  # the two in profit
    asyncio.run(algo.backend.aclose())


def test_top_trade_rate_guards_a_new_position_at_once(broker, monkeypatch):
    """With the flip exit on, a position is guarded from its entry fill, not
    from the next scan up to a minute later (live, a trade peaked and
    reversed in exactly that unwatched gap)."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "FLIP_EXIT", True)
    _ttr_market(broker, ["AAA"])
    _ttr_book(broker, "AAA", 0.8)
    _ttr_signal(algo, ["AAA"])
    assert "AAA" in algo.active_positions
    assert list(algo.guarding) == ["AAA"]


def test_top_trade_rate_price_floor_is_two_dollars(broker, monkeypatch):
    """Stocks from $2 up are watched; below $2 they are not."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    assert tt.MIN_PRICE == 2.0
    _ttr_market(broker, ["PENNY", "THREE", "DEAR"])
    for symbol, scale in (("PENNY", 50 / 1.5), ("THREE", 50 / 3)):
        broker.history[symbol] = [
            b | {k: b[k] / scale for k in ("open", "high", "low", "close")}
            for b in broker.history[symbol]
        ]

    async def run():
        await algo.refresh_watch(["PENNY", "THREE", "DEAR"])
        await algo.backend.aclose()

    monkeypatch.setattr(tt, "DEPTH_LINES", 3)
    asyncio.run(run())
    assert set(algo.watching) == {"THREE", "DEAR"}


def test_top_trade_rate_enters_only_on_a_new_lean(broker, monkeypatch):
    """A book that already leans when its turn starts never fires; once it has
    been seen calm, a lean that builds up does."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    monkeypatch.setattr(tt, "FRESH_LEAN_BELOW", 0.25)
    _ttr_market(broker, ["AAA"])
    _ttr_book(broker, "AAA", 0.8)  # leaning from the first read

    async def polls(n):
        for _ in range(n):
            await algo.poll_depth()

    async def run():
        await algo.refresh_watch(["AAA"])
        await polls(3 * tt.IMBALANCE_WINDOW)
        standing = dict(algo.active_positions)
        _ttr_book(broker, "AAA", 0.0)  # the lean fades...
        await polls(tt.IMBALANCE_WINDOW)
        _ttr_book(broker, "AAA", 0.8)  # ...and builds up again
        await polls(tt.IMBALANCE_WINDOW)
        await algo.backend.aclose()
        return standing

    standing = asyncio.run(run())
    assert standing == {}
    assert "AAA" in algo.active_positions


def test_top_trade_rate_cooldowns_are_short():
    import top_trade_rate_algo as tt

    assert tt.COOLDOWN_MINUTES == 10 and tt.WINNER_COOLDOWN_MINUTES == 5


def test_news_relevance_and_story_dedupe(monkeypatch):
    """The two filters added after the 2026-11-23 backtest: peer stories filed
    under a symbol, and the same story retold with new numbers."""
    import news_sentiment_algo as nsa

    assert nsa.names_company("MSFT", "Microsoft raises guidance")
    assert nsa.names_company("GOOGL", "alphabet beats estimates")
    assert nsa.names_company("AMD", "AMD stock soars")
    assert not nsa.names_company("MSFT", "Hewlett Packard Enterprise Co. Stock Rises 9.2%")
    assert not nsa.names_company("AMD", "Diamond prices fall")  # whole words only

    monkeypatch.setattr(nsa, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(nsa, "SYMBOLS", ["NVDA"])
    algo = nsa.NewsSentimentAlgo()
    first = "Marvell Stock Soars 24%. Why Nvidia CEO Says It Will Hit $1 Trillion. -- Barrons.com"
    again = "Marvell Stock Soars 18%. Why Nvidia CEO Says It Will Hit $1 Trillion. -- Barrons.com"
    assert not algo._is_rewrite("NVDA", first)  # off by default
    assert not algo._is_rewrite("NVDA", again)
    monkeypatch.setattr(nsa, "DEDUPE_JACCARD", 0.6)
    assert not algo._is_rewrite("NVDA", first)
    assert algo._is_rewrite("NVDA", again)
    assert not algo._is_rewrite("NVDA", "Nvidia downgraded at a major bank")
    monkeypatch.setattr(nsa, "now_ny", lambda: FAKE_NOW + timedelta(hours=25))
    assert not algo._is_rewrite("NVDA", again)  # older than DEDUPE_HOURS


def test_news_sentiment_enters_only_in_entry_sessions(broker, monkeypatch):
    import news_sentiment_algo as nsa

    monkeypatch.setattr(nsa, "now_ny", lambda: FAKE_NOW)  # 10:00, RTH
    monkeypatch.setattr(nsa, "SYMBOLS", ["AAPL"])
    monkeypatch.setattr(nsa, "ENTRY_SESSIONS", {"EXT"})
    broker.quotes["AAPL"] = {"symbol": "AAPL", "bid": 199.98, "ask": 200.02, "last": 200.0}
    broker.news["AAPL"] = []
    algo = nsa.NewsSentimentAlgo()
    algo.backend.http = broker.client()

    async def run():
        await algo._baseline_seen()
        stamp = (FAKE_NOW - timedelta(minutes=2)).astimezone(UTC).isoformat(sep=" ")
        broker.news["AAPL"] = [
            {"articleId": "n", "headline": "Apple Q4 earnings beat, record revenue", "time": stamp}
        ]
        algo._last_news_poll = None
        await algo._cycle()
        assert not algo.active and not broker.orders  # RTH isn't an entry session here
        monkeypatch.setattr(nsa, "ENTRY_SESSIONS", {"RTH"})
        broker.news["AAPL"].insert(
            0,
            {"articleId": "m", "headline": "Apple beats estimates, raises guidance", "time": stamp},
        )
        algo._last_news_poll = None
        await algo._cycle()
        assert "AAPL" in algo.active  # the same kind of headline enters once RTH is allowed

    asyncio.run(run())


def _soxl_with_disaster_stop(broker, monkeypatch, pct=0.06):
    import soxl_soxs_momentum_algo as sx

    monkeypatch.setattr(sx, "DISASTER_STOP_PCT", pct)
    monkeypatch.setattr(sx, "CANCEL_CONFIRM_SECONDS", 1.0)
    monkeypatch.setattr(sx, "now_ny", lambda: FAKE_NOW)
    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()
    broker.quotes["SOXL"] = {"symbol": "SOXL", "bid": 30.0, "ask": 30.02, "spread_pct": 0.0007}
    return sx, algo


def test_soxl_disaster_stop_is_off_by_default(broker, monkeypatch):
    import soxl_soxs_momentum_algo as sx

    assert sx.DISASTER_STOP_PCT == 0
    _, algo = _soxl_with_disaster_stop(broker, monkeypatch, pct=0)

    async def run():
        await algo._enter("SOXL", "RTH")
        await algo._cycle()
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="BUY") and not broker.orders_of("stop")


def test_soxl_disaster_stop_rests_after_entry_and_is_cancelled_before_the_exit(broker, monkeypatch):
    sx, algo = _soxl_with_disaster_stop(broker, monkeypatch)

    async def run():
        await algo._enter("SOXL", "RTH")
        (stop,) = broker.orders_of("stop")
        entry = broker.positions["SOXL"]["avgCost"]
        assert stop["action"] == "SELL" and stop["quantity"] == broker.positions["SOXL"]["position"]
        assert stop["stop_price"] == round(entry * 0.94, 2)
        assert stop["limit_price"] == round(stop["stop_price"] * (1 - sx.DISASTER_LIMIT_PCT), 2)
        assert stop["tif"] == "GTC" and stop["outside_rth"] is True
        # The next cycles leave the working stop alone.
        await algo._ensure_disaster_stop(await algo._current_holding())
        assert len(broker.orders_of("stop")) == 1

        requests_before = len(broker.requests)
        assert await algo._exit(await algo._current_holding(), "regime-flip", "RTH")
        later = [r.url.path for r in broker.requests[requests_before:]]
        cancel = later.index(f"/orders/cancel/{stop['orderId']}")
        assert cancel < later.index("/orders/limit"), "sold before the stop was cancelled"
        assert algo._dstop is None
        await algo.backend.aclose()

    asyncio.run(run())


def test_soxl_does_not_sell_while_the_stop_cancel_is_unconfirmed(broker, monkeypatch):
    """Two live sells on one position could sell it twice."""
    _, algo = _soxl_with_disaster_stop(broker, monkeypatch)

    async def stuck():
        return "PendingCancel"

    async def run():
        await algo._enter("SOXL", "RTH")
        monkeypatch.setattr(algo, "_stop_state", stuck)
        sells = len(broker.orders_of("limit", action="SELL"))
        assert not await algo._exit(await algo._current_holding(), "stop", "RTH")
        assert len(broker.orders_of("limit", action="SELL")) == sells
        assert algo._dstop is not None
        await algo.backend.aclose()

    asyncio.run(run())


def test_soxl_disaster_stop_filled_at_ib_starts_a_cooldown(broker, monkeypatch):
    _, algo = _soxl_with_disaster_stop(broker, monkeypatch)

    async def run():
        await algo._enter("SOXL", "RTH")
        (stop,) = broker.orders_of("stop")
        broker.status[stop["orderId"]] = "Filled"
        broker.positions.pop("SOXL")
        await algo._ensure_disaster_stop(await algo._current_holding())
        assert algo._dstop is None and algo._in_cooldown()
        assert len(broker.orders_of("stop")) == 1  # nothing new placed
        await algo.backend.aclose()

    asyncio.run(run())


def test_soxl_adopted_holding_gets_a_disaster_stop(broker, monkeypatch):
    """After a restart (startup cancels old orders) the held position is
    covered again on the first cycle."""
    _, algo = _soxl_with_disaster_stop(broker, monkeypatch)
    broker.positions["SOXL"] = {"symbol": "SOXL", "position": 31, "avgCost": 31.65}
    algo.backend.ledger.add("SOXL", 31)

    async def run():
        await algo._ensure_disaster_stop(await algo._current_holding())
        await algo.backend.aclose()

    asyncio.run(run())
    (stop,) = broker.orders_of("stop")
    assert (stop["quantity"], stop["stop_price"]) == (31, round(31.65 * 0.94, 2))


def test_soxl_disaster_stop_survives_the_positions_lag_after_a_fill(broker, monkeypatch):
    """Paper 2026-11-25: right after a fill IB's position list didn't show it
    yet, so the stop wasn't placed. It comes from the fill now, and a stop
    younger than a minute isn't cancelled for a position not yet visible."""
    _, algo = _soxl_with_disaster_stop(broker, monkeypatch)
    real_handler = broker.handler

    def lagging(request):
        if request.url.path == "/positions/":
            import httpx

            return httpx.Response(200, json={"success": True, "data": []})
        return real_handler(request)

    broker.handler = lagging

    async def run():
        algo.backend.http = broker.client()
        await algo._enter("SOXL", "RTH")
        (stop,) = broker.orders_of("stop")
        assert stop["quantity"] > 0 and algo._dstop is not None
        await algo._ensure_disaster_stop(await algo._current_holding())  # still lagging
        assert stop["orderId"] not in broker.cancelled and algo._dstop is not None
        await algo.backend.aclose()

    asyncio.run(run())


def test_soxl_startup_waits_for_a_pending_cancel(broker, monkeypatch):
    """Paper 2026-11-25: right after the startup cancel IB listed the old stop
    as PendingCancel; a new stop must not go out until it is gone."""
    sx, algo = _soxl_with_disaster_stop(broker, monkeypatch)
    monkeypatch.setattr(sx, "CANCEL_CONFIRM_SECONDS", 5.0)
    old = {
        "orderId": 7,
        "symbol": "SOXL",
        "status": "PreSubmitted",
        "orderType": "STP LMT",
        "orderRef": "algo:soxl_soxs",
    }
    broker.open_orders = [old]
    reads = []
    real_handler = broker.handler

    def handler(request):
        if request.url.path == "/orders/open":
            reads.append(1)
            old["status"] = (
                ("PreSubmitted", "PendingCancel", "PendingCancel")[len(reads) - 1]
                if len(reads) < 4
                else "Cancelled"
            )
        return real_handler(request)

    broker.handler = handler

    async def run():
        algo.backend.http = broker.client()
        await algo._cancel_working_orders("SOXL", "SOXS")
        await algo.backend.aclose()

    asyncio.run(run())
    assert 7 in broker.cancelled and len(reads) == 4  # waited, and stopped once it was gone


def _orb_restart(broker, monkeypatch, symbol, shares, avg_cost, orders):
    import opening_range_breakout_algo as orb

    monkeypatch.setattr(orb, "now_ny", lambda: FAKE_NOW.replace(hour=11, minute=32))
    broker.positions.clear()
    broker.orders.clear()
    broker.cancelled.clear()
    broker.positions[symbol] = {
        "symbol": symbol,
        "position": shares,
        "avgCost": avg_cost,
        "marketPrice": avg_cost,
    }
    broker.open_orders = orders
    algo = orb.OpeningRangeBreakoutAlgo()
    algo.backend.http = broker.client()
    algo.backend.ledger.add(symbol, shares)

    async def run():
        await algo._reconcile()
        await algo.backend.aclose()

    asyncio.run(run())
    return algo.active[symbol]


def _stop(oid, symbol, price, kind="STP", ref="algo:orb"):
    return {
        "orderId": oid,
        "symbol": symbol,
        "action": "SELL",
        "orderType": kind,
        "quantity": 4,
        "auxPrice": price,
        "orderRef": ref,
        "status": "PreSubmitted",
    }


def test_orb_restart_keeps_the_working_stop_instead_of_adding_one(broker, monkeypatch):
    """Paper 2026-11-27 11:32: the restart placed a 1% stop next to the
    working one, so AVGO / TSLA / QCOM each had two live SELL stops (an
    over-sell into a short if both fire). The working stop is adopted, and its
    price restores the state: below entry it is the initial stop (R)."""
    pos = _orb_restart(broker, monkeypatch, "META", 4, 175.50, [_stop(41, "META", 172.35)])
    assert broker.orders_of("stop") == [] and broker.cancelled == []
    assert (pos.hard_stop_id, pos.stop_price, pos.breakeven_moved) == (41, 172.35, False)


def test_orb_restart_adopts_a_ratcheted_stop_and_a_trail(broker, monkeypatch):
    pos = _orb_restart(broker, monkeypatch, "META", 4, 175.50, [_stop(41, "META", 176.10)])
    assert broker.orders_of("stop") == []
    assert pos.hard_stop_id == 41 and (pos.breakeven_moved, pos.breakeven_price) == (True, 176.10)

    pos = _orb_restart(
        broker, monkeypatch, "TSLA", 1, 398.76, [_stop(42, "TSLA", None, kind="TRAIL")]
    )
    assert broker.orders_of("stop") == [] and broker.orders_of("trailing-stop") == []
    assert (pos.trailing_id, pos.trailing_placed, pos.hard_stop_id) == (42, True, None)


def test_orb_restart_cancels_duplicate_stops_and_ignores_other_owners(broker, monkeypatch):
    """A position left with two stops (the old bug) keeps the most protective
    one; a stop that isn't this algo's is neither adopted nor cancelled, and
    with none of its own the algo places its 1% stop."""
    pos = _orb_restart(
        broker,
        monkeypatch,
        "AMD",
        3,
        311.39,
        [
            _stop(51, "AMD", 307.03),
            _stop(52, "AMD", 308.28),
            _stop(53, "AMD", 300.0, ref="manual:mcp"),
        ],
    )
    assert broker.cancelled == [51] and pos.hard_stop_id == 52 and broker.orders_of("stop") == []

    pos = _orb_restart(
        broker, monkeypatch, "NVDA", 2, 180.0, [_stop(61, "NVDA", 170.0, ref="manual:mcp")]
    )
    (placed,) = broker.orders_of("stop")
    assert broker.cancelled == [] and placed["stop_price"] == round(180.0 * 0.99, 2)
    assert pos.hard_stop_id == placed["orderId"]


def test_orb_restart_waits_out_an_unreadable_order_list_and_adopts_the_working_stop(
    broker, monkeypatch
):
    """A failed /orders/open read used to read as "no stop working": the restart placed a second
    full-size stop next to the live one (both firing = an over-sell into a short)."""
    from utils import client

    monkeypatch.setattr(client, "OPEN_ORDERS_PAUSE", 0.0)
    broker.open_orders_fail = 2
    pos = _orb_restart(broker, monkeypatch, "META", 4, 175.50, [_stop(41, "META", 176.10)])
    assert broker.orders_of("stop") == [] and pos.hard_stop_id == 41


@pytest.mark.parametrize(
    "module, cls, method",
    [
        ("opening_range_breakout_algo", "OpeningRangeBreakoutAlgo", "_reconcile"),
        ("gap_continuation_algo", "GapContinuationAlgo", "_reconcile"),
        ("top_trade_rate_algo", "TopTradeRateAlgo", "_reconcile_existing_positions"),
    ],
)
def test_a_restart_that_cannot_read_the_orders_places_no_stop_and_stops(
    broker, monkeypatch, module, cls, method
):
    import importlib

    from utils import client

    mod = importlib.import_module(module)
    monkeypatch.setattr(mod, "now_ny", lambda: FAKE_NOW.replace(hour=11, minute=32))
    monkeypatch.setattr(client, "OPEN_ORDERS_PAUSE", 0.0)
    broker.open_orders_fail = 10**6
    broker.positions["META"] = {
        "symbol": "META", "position": 4, "avgCost": 175.5, "marketPrice": 175.5,
    }  # fmt: skip
    algo = getattr(mod, cls)()
    algo.backend.http = broker.client()
    algo.backend.ledger.add("META", 4)

    async def run():
        try:
            with pytest.raises(RuntimeError, match="open orders unreadable"):
                await getattr(algo, method)()
        finally:
            await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("stop") == [] and broker.orders_of("trailing-stop") == []


def test_soxl_never_reads_an_unreadable_order_list_as_cancels_confirmed(broker, monkeypatch):
    import soxl_soxs_momentum_algo as soxl

    monkeypatch.setattr(soxl, "CANCEL_CONFIRM_SECONDS", 3.0)
    algo = soxl.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()
    broker.open_orders = [
        {
            "orderId": 9,
            "symbol": "SOXL",
            "action": "SELL",
            "status": "Submitted",
            "secType": "STK",
            "orderRef": "algo:soxl_soxs",
        }
    ]
    broker.open_orders_fail = 1  # the first read fails: asked again
    monkeypatch.setattr("utils.client.OPEN_ORDERS_PAUSE", 0)

    async def run():
        reads = []
        real = algo.backend.open_orders

        async def listing():  # the cancel's confirmation reads fail, then show it done
            reads.append(1)
            if len(reads) <= 2:
                return await real()
            if len(reads) < 5:
                return None
            return [{**broker.open_orders[0], "status": "Cancelled"}]

        monkeypatch.setattr(algo.backend, "open_orders", listing)
        assert await algo._cancel_working_orders("SOXL") == 1
        assert len(reads) == 5  # waited through the unreadable reads
        await algo.backend.aclose()

    asyncio.run(run())


def test_pairs_residual_side_rules():
    """A-L levels: open beyond +-RES_ENTRY_S, close a long above RES_EXIT_LONG and a
    short below RES_EXIT_SHORT, close on an unusable fit, and the same day's score
    may open the other side right after a close (as backtested)."""
    import pairs_stat_arb_algo as ps

    k = ps.RES_ENTRY_S
    assert ps.residual_side(0, -k - 0.01) == 1 and ps.residual_side(0, k + 0.01) == -1
    assert ps.residual_side(0, -k + 0.01) == 0 and ps.residual_side(0, None) == 0
    assert ps.residual_side(1, ps.RES_EXIT_LONG - 0.01) == 1  # still cheap: keep
    assert ps.residual_side(1, ps.RES_EXIT_LONG + 0.01) == 0  # reverted: close
    assert ps.residual_side(-1, ps.RES_EXIT_SHORT + 0.01) == -1
    assert ps.residual_side(-1, ps.RES_EXIT_SHORT - 0.01) == 0
    assert ps.residual_side(1, None) == 0  # fit no longer mean-reverting: close
    assert ps.residual_side(1, k + 0.01) == -1  # closed and opened short the same day
    # VIX too low: kept or closed as ever, nothing new, not even the other side after a close
    assert ps.residual_side(0, -k - 0.01, may_open=False) == 0
    assert ps.residual_side(1, ps.RES_EXIT_LONG - 0.01, may_open=False) == 1
    assert ps.residual_side(-1, ps.RES_EXIT_SHORT + 0.01, may_open=False) == -1
    assert ps.residual_side(1, k + 0.01, may_open=False) == 0


# VIX before Thursday 2026-07-02 and Monday 07-06 (Friday 07-03 is a holiday)
VIX_HIGH = [{"date": "2026-07-01", "close": 24.0}, {"date": "2026-07-02", "close": 20.0}]


def _residual_market(seed=3, n=61):
    """An ETF random walk and a stock = ETF x exp(X), X an AR(1) with b 0.7: a
    residual that mean-reverts in a couple of days (a usable fit)."""
    import random

    rnd = random.Random(seed)
    etf, x, stock = [50.0], 0.0, []
    for _ in range(n - 1):
        etf.append(etf[-1] * (1 + rnd.gauss(0, 0.01)))
    for e in etf:
        x = 0.7 * x + rnd.gauss(0, 0.005)
        stock.append(e * 2 * math.exp(x))
    return stock, etf


def test_pairs_residual_book_opens_hedged_and_closes_on_reversion(broker, monkeypatch):
    """At 15:52 a stock 3% below what its ETF implies (s << -RES_ENTRY_S) opens
    long RES_LEG_NOTIONAL with a beta x dollars ETF short; the next day a
    restarted algo (the book is its owned positions) sees the residual back
    above RES_EXIT_LONG and closes the stock, then flattens the hedge.
    Nothing is decided outside the window, and the sleep wakes for it."""
    import pairs_stat_arb_algo as ps

    monkeypatch.setattr(ps, "PAIRS", [])
    monkeypatch.setattr(ps, "RES_UNIVERSE", {"AAA": "XLF"})
    stock, etf = _residual_market()
    broker.history["VIX"] = VIX_HIGH
    broker.history["AAA"] = daily_bars(stock[:-1])
    broker.history["XLF"] = daily_bars(etf[:-1])

    def quote(sym, px):
        broker.quotes[sym] = {
            "symbol": sym,
            "bid": round(px - 0.01, 2),
            "ask": round(px + 0.01, 2),
            "last": px,
            "spread_pct": 0.0004,
        }

    cheap = stock[-1] * 0.97  # a one-day shock is in the fit too, which caps |s| near 2
    quote("AAA", cheap)
    quote("XLF", etf[-1])
    s, beta = ps.residual_sscore([*stock[:-1], cheap], etf)
    assert s < -ps.RES_ENTRY_S, f"fixture s={s:.2f}"

    day1 = datetime(2026, 7, 2, 15, 52, tzinfo=NY)
    now = {"t": datetime(2026, 7, 2, 15, 47, tzinfo=NY)}
    monkeypatch.setattr(ps, "now_ny", lambda: now["t"])

    async def run():
        algo = ps.PairsStatArbAlgo()
        algo.backend.http = broker.client()
        await algo._cycle()  # 15:47: before the window
        assert not broker.orders
        assert algo._sleep_seconds() == 60  # wakes each minute until 15:50

        now["t"] = day1
        await algo._cycle()
        shares = int(ps.RES_LEG_NOTIONAL // cheap)
        assert broker.positions["AAA"]["position"] == shares
        hedge = -round(beta * shares * cheap / etf[-1])
        assert hedge < 0 and broker.positions["XLF"]["position"] == hedge
        n = len(broker.orders)
        await algo._cycle()  # decided once a day
        assert len(broker.orders) == n
        assert algo._sleep_seconds() == ps.CYCLE_SECONDS
        await algo.backend.aclose()

        # Next session (Mon; Fri 07-03 is a holiday), a fresh process: reverted -> close both.
        now["t"] = day1 + timedelta(days=4)
        quote("AAA", stock[-1] * 1.01)
        assert ps.residual_sscore([*stock[:-1], stock[-1] * 1.01], etf)[0] > ps.RES_EXIT_LONG
        algo = ps.PairsStatArbAlgo()
        algo.backend.http = broker.client()
        await algo._cycle()
        assert "AAA" not in broker.positions and "XLF" not in broker.positions
        sells = broker.orders_of("limit", action="SELL")
        assert sells[-1]["symbol"] == "AAA" and sells[-1]["quantity"] == shares
        assert broker.orders_of("limit", action="BUY")[-1]["symbol"] == "XLF"
        await algo.backend.aclose()

    asyncio.run(run())


def test_pairs_residual_hedge_uses_the_fills_when_positions_lag(broker, monkeypatch):
    """Paper e2e 2026-11-27: right after the BAC fill IB's position list didn't
    show it, so the hedge read no stock and stayed 0. It is sized from this
    pass's fills now."""
    import httpx
    import pairs_stat_arb_algo as ps

    monkeypatch.setattr(ps, "PAIRS", [])
    monkeypatch.setattr(ps, "RES_UNIVERSE", {"AAA": "XLF"})
    stock, etf = _residual_market()
    broker.history["VIX"] = VIX_HIGH
    broker.history["AAA"] = daily_bars(stock[:-1])
    broker.history["XLF"] = daily_bars(etf[:-1])
    cheap = stock[-1] * 0.97
    for sym, px in (("AAA", cheap), ("XLF", etf[-1])):
        broker.quotes[sym] = {
            "symbol": sym,
            "bid": round(px - 0.01, 2),
            "ask": round(px + 0.01, 2),
            "last": px,
            "spread_pct": 0.0004,
        }
    _, beta = ps.residual_sscore([*stock[:-1], cheap], etf)
    monkeypatch.setattr(ps, "now_ny", lambda: datetime(2026, 7, 2, 15, 52, tzinfo=NY))
    real_handler = broker.handler

    def lagging(request):  # the stock leg never shows up in /positions/ during this pass
        response = real_handler(request)
        if request.url.path == "/positions/":
            rows = [p for p in response.json()["data"] if p.get("symbol") != "AAA"]
            return httpx.Response(200, json={"success": True, "data": rows})
        return response

    broker.handler = lagging

    async def run():
        algo = ps.PairsStatArbAlgo()
        algo.backend.http = broker.client()
        await algo._cycle()
        await algo.backend.aclose()

    asyncio.run(run())
    shares = int(ps.RES_LEG_NOTIONAL // cheap)
    assert broker.positions["AAA"]["position"] == shares
    assert broker.positions["XLF"]["position"] == -round(beta * shares * cheap / etf[-1]) < 0


def test_pairs_residual_logs_the_stocks_it_skips(broker, monkeypatch):
    """CVX was skipped silently in the 11-27 e2e: a stock with too little
    history, or no price today, is now named in the log."""
    import pairs_stat_arb_algo as ps

    monkeypatch.setattr(ps, "PAIRS", [])
    monkeypatch.setattr(ps, "RES_UNIVERSE", {"AAA": "XLF", "BBB": "XLF", "CCC": "XLF"})
    stock, etf = _residual_market()
    broker.history["AAA"] = daily_bars(stock[:-1])
    broker.history["BBB"] = daily_bars(stock[:10])  # too short a history
    broker.history["CCC"] = daily_bars(stock[:-1])
    broker.history["XLF"] = daily_bars(etf[:-1])
    for sym, px in (("AAA", stock[-1]), ("BBB", stock[-1]), ("XLF", etf[-1])):
        broker.quotes[sym] = {"symbol": sym, "bid": px - 0.01, "ask": px + 0.01, "last": px,
                              "spread_pct": 0.0004}  # fmt: skip
    broker.quotes["CCC"] = {"symbol": "CCC", "bid": None, "ask": None, "last": None,
                            "spread_pct": None}  # fmt: skip
    lines: list[str] = []
    monkeypatch.setattr(ps, "log", lines.append)
    monkeypatch.setattr(ps, "now_ny", lambda: datetime(2026, 7, 2, 15, 52, tzinfo=NY))

    async def run():
        algo = ps.PairsStatArbAlgo()
        algo.backend.http = broker.client()
        await algo._cycle()
        await algo.backend.aclose()

    asyncio.run(run())
    assert any("skipped 1 stock(s), short history: BBB" in x for x in lines), lines
    assert any("skipped 1 stock(s), no price: CCC" in x for x in lines), lines


def test_rsi_pullback_ibs_is_where_the_close_sits_in_the_days_range():
    import rsi_pullback_algo as rp

    assert rp.ibs({"high": 12.0, "low": 10.0, "close": 10.5}) == 0.25
    assert rp.ibs({"high": 12.0, "low": 10.0, "close": 12.0}) == 1.0
    assert rp.ibs({"high": 10.0, "low": 10.0, "close": 10.0}) is None  # flat bar
    assert rp.ibs(None) is None and rp.ibs({"close": 1.0}) is None


def test_rsi_pullback_logs_ibs_at_each_entry(broker, monkeypatch):
    import rsi_pullback_algo as rp

    clock = {"now": FAKE_NOW.replace(hour=15, minute=51)}
    monkeypatch.setattr(rp, "now_ny", lambda: clock["now"])
    monkeypatch.setattr(rp, "SYMBOLS", ["SPY"])
    lines: list[str] = []
    monkeypatch.setattr(rp, "log", lines.append)
    up = [100 + 0.2 * i for i in range(250)]
    bars = daily_bars([*up, up[-1] - 2, up[-1] - 4])
    last = up[-1] - 4
    bars[-1].update(
        high=last + 3.0, low=last - 1.0
    )  # range 4 points, close 1 above its low: IBS 0.25
    broker.history["SPY"] = bars
    broker.quotes["SPY"] = {"symbol": "SPY", "bid": 145.69, "ask": 145.71, "last": 145.70,
                            "spread_pct": 0.0001, "live": True}  # fmt: skip

    async def run():
        algo = rp.RsiPullbackAlgo()
        algo.backend.http = broker.client()
        await algo._cycle()
        await algo.backend.aclose()

    asyncio.run(run())
    bought = [x for x in lines if "BOUGHT" in x]
    assert len(bought) == 1 and "IBS 0.25" in bought[0], lines


def test_pairs_exits_log_their_realized_pnl(broker, monkeypatch):
    """pnl_check compares the scorecard with each algo's ``realized=`` / ``pnl=`` exit lines;
    pairs logged none, so every pairs day read as a mismatch (12-02: scorecard +108.18 vs 0).
    A fill that shrinks the algo's own position logs its P&L against the average cost; an
    opening fill logs nothing."""
    import pairs_stat_arb_algo as ps

    lines = []
    monkeypatch.setattr(ps, "log", lines.append)
    broker.quotes["XLF"] = {
        "symbol": "XLF",
        "bid": 50.0,
        "ask": 50.02,
        "last": 50.01,
        "spread_pct": 0.0004,
    }

    async def run():
        algo = ps.PairsStatArbAlgo()
        algo.backend.http = broker.client()
        await algo._marketable_leg("XLF", "SELL", 10, gate_spread=False)  # opens a short
        assert not [x for x in lines if "realized=" in x]
        broker.positions["XLF"]["avgCost"] = 51.0
        await algo._marketable_leg("XLF", "BUY", 4, gate_spread=False)  # cuts it to 6
        await algo.backend.aclose()

    asyncio.run(run())
    realized = [x for x in lines if "realized=" in x]
    buy = round(50.02 * (1 + ps.QUOTE_BUFFER_PCT), 2)
    assert len(realized) == 1 and realized[0].endswith(f"realized={(51.0 - buy) * 4:+.2f} est.")
    assert realized[0].startswith("[XLF] closed 4 of 10")


def test_pairs_logs_a_close_net_from_the_orders_fills(broker, monkeypatch):
    """12-07: pairs' 4 exits logged 4.07 under the scorecard's gross: IB's average cost carries the
    entry commission. A closing order logs IB's realized P&L of its own fills (after both
    commissions, as the scorecard's net); an order that also opened shares keeps the estimate."""
    import pairs_stat_arb_algo as ps

    lines = []
    monkeypatch.setattr(ps, "log", lines.append)
    broker.quotes["XLF"] = {"symbol": "XLF", "bid": 50.0, "ask": 50.02, "last": 50.01, "spread_pct": 0.0004}  # fmt: skip
    broker.positions["XLF"] = {"symbol": "XLF", "position": -10, "avgCost": 51.0}
    rows = []

    async def executions():
        oid = broker.orders[-1]["orderId"]
        return [r | {"orderId": oid} for r in rows]

    async def run():
        algo = ps.PairsStatArbAlgo()
        algo.backend.http = broker.client()
        algo.backend.ledger.add("XLF", -10)
        monkeypatch.setattr(algo.backend, "executions", executions)
        rows[:] = [{"symbol": "XLF", "side": "BOT", "shares": 4.0, "realizedPNL": 2.91}]
        await algo._marketable_leg("XLF", "BUY", 4, gate_spread=False)  # cuts the short to 6
        assert lines[-1].endswith("realized=+2.91 net"), lines
        rows[:] = [  # another order's fill never counts
            {"symbol": "XLF", "side": "BOT", "shares": 4.0, "realizedPNL": 2.91, "orderId": -1}
        ]
        monkeypatch.setattr(algo.backend, "executions", lambda: _rows(rows))
        await algo._marketable_leg("XLF", "BUY", 4, gate_spread=False)
        assert lines[-1].endswith(" est."), lines
        monkeypatch.setattr(algo.backend, "executions", executions)
        rows[:] = [{"symbol": "XLF", "side": "BOT", "shares": 12.0, "realizedPNL": 9.0}]
        broker.positions["XLF"]["position"] = -2
        await algo._marketable_leg("XLF", "BUY", 12, gate_spread=False)  # closes 2, opens 10
        assert lines[-1].startswith("[XLF] closed 2 of 2") and lines[-1].endswith(" est."), lines
        await algo.backend.aclose()

    asyncio.run(run())


async def _rows(rows):
    return rows


def _ttr_close_refused(broker, monkeypatch, status, held):
    """top trade rate's flip / time close refused with ``status`` while the account holds
    ``held`` shares of the short (0 = none); returns the algo and the stops placed after."""
    tt, algo = _ttr_algo(broker, monkeypatch)
    pos = _ttr_short(tt, native=True, hard_stop_id=7, adjust_trigger=49.5)
    algo.active_positions["ABC"] = pos
    broker.close_status["ABC"] = status
    if held:
        broker.positions["ABC"] = {"symbol": "ABC", "position": -held, "marketPrice": 50.1}

    async def run():
        await algo._close_now(pos, "time")
        await algo.backend.aclose()

    asyncio.run(run())
    assert 7 in broker.cancelled  # the broker stop goes first, as before
    return algo, broker.orders_of("stop")


def test_top_trade_rate_close_found_flat_places_no_stop(broker, monkeypatch):
    """A close answered 404 (a broker exit flattened it a moment earlier, ABNB 11-27 / SPCX
    12-01) with the account flat: no stop, which would open a long if it filled; the
    position is left for the next positions read to book the exit."""
    algo, stops = _ttr_close_refused(broker, monkeypatch, 404, held=0)
    assert stops == []
    assert "ABC" in algo.active_positions


def test_top_trade_rate_close_found_flat_sizes_the_stop_to_what_is_held(broker, monkeypatch):
    _, stops = _ttr_close_refused(broker, monkeypatch, 404, held=4)
    assert [(s["quantity"], s["action"]) for s in stops] == [(4, "BUY")]


def test_top_trade_rate_failed_close_re_places_the_full_stop(broker, monkeypatch):
    """Any other failure: the full protective stop goes back, as before."""
    _, stops = _ttr_close_refused(broker, monkeypatch, 500, held=10)
    assert [(s["quantity"], s["action"]) for s in stops] == [(10, "BUY")]


# --- a stop / trail cancelled before an exit sell: confirmed first (it can fill while cancelling) ---


def _vwap_pos(broker, monkeypatch, shares=10):
    import vwap_reversion_algo as vr

    import utils.client as client_mod

    monkeypatch.setattr(vr, "now_ny", lambda: FAKE_NOW.replace(hour=11))
    monkeypatch.setattr(client_mod, "CANCEL_CONFIRM_SECONDS", 0.05)
    algo = vr.VwapReversionAlgo()
    algo.backend.http = broker.client()
    stop = {
        "symbol": "DIA",
        "action": "SELL",
        "quantity": shares,
        "stop_price": 495.0,
        "_kind": "stop",
        "orderId": 88,
    }
    broker.orders.append(stop)
    broker.positions["DIA"] = {
        "symbol": "DIA",
        "position": shares,
        "avgCost": 500.0,
        "marketPrice": 505.0,
    }
    broker.quotes["DIA"] = {
        "symbol": "DIA",
        "bid": 504.9,
        "ask": 505.1,
        "last": 505.0,
        "spread_pct": 0.0004,
    }
    pos = vr.ActivePosition(
        "DIA", 1, shares, 500.0, 495.0, FAKE_NOW.replace(hour=10), 505.0, hard_stop_id=88
    )
    algo.active["DIA"] = pos
    return algo, pos


def test_vwap_exit_never_sells_what_its_stop_sold_while_cancelling(broker, monkeypatch):
    """The stop filled between the cancel and IB's answer: a full-size sell would open a short."""
    algo, pos = _vwap_pos(broker, monkeypatch)
    broker.cancel_ends[88] = ("Filled", 10)
    broker.positions.clear()

    async def run():
        assert await algo._close_position(pos, "vwap") is False
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == [] and len(broker.orders_of("stop")) == 1
    assert pos.hard_stop_id is None and "DIA" in algo.active  # _monitor books it from the fills


def test_vwap_exit_waits_while_its_stop_cancel_is_unconfirmed(broker, monkeypatch):
    algo, pos = _vwap_pos(broker, monkeypatch)
    broker.cancel_ends[88] = ("PendingCancel", 0)

    async def run():
        assert await algo._close_position(pos, "vwap") is False
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == [] and pos.hard_stop_id == 88


def test_vwap_exit_after_a_partly_filled_stop_protects_what_is_left(broker, monkeypatch):
    algo, pos = _vwap_pos(broker, monkeypatch)
    broker.cancel_ends[88] = ("Cancelled", 6)
    broker.positions["DIA"]["position"] = 4

    async def run():
        assert await algo._close_position(pos, "vwap") is False
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == []
    assert pos.shares == 4 and broker.orders_of("stop")[-1]["quantity"] == 4
    assert pos.hard_stop_id == broker.orders_of("stop")[-1]["orderId"]
    assert algo.daily_pnl == pytest.approx((495.0 - 500.0) * 6)


def test_vwap_exit_reads_what_its_stop_sold_from_the_stop_not_the_positions(broker, monkeypatch):
    """The stop's own fill count says what it sold: positions that still show the shares (they lag
    the fill) don't hold the exit back, and nothing is sold."""
    algo, pos = _vwap_pos(broker, monkeypatch)
    broker.cancel_ends[88] = ("Filled", 10)  # the positions still show 10

    async def run():
        assert await algo._close_position(pos, "vwap") is False
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == [] and len(broker.orders_of("stop")) == 1
    assert pos.hard_stop_id is None and algo.backend.ledger.shares("DIA") == 0


def test_vwap_exit_on_a_shared_symbol_never_counts_the_others_shares(broker, monkeypatch):
    """The account holds 100 more DIA than VWAP's 10 (another owner). Its stop sold all 10 while
    cancelling: no endless retry, nothing re-protected or sold, and the next positions read books
    the exit. Sold 6 of 10: only VWAP's 4 are re-protected, not the account's 104."""
    algo, pos = _vwap_pos(broker, monkeypatch)
    algo.backend.ledger.add("DIA", 10)
    broker.positions["DIA"]["position"] = 100  # the others' shares; VWAP's 10 are gone
    broker.cancel_ends[88] = ("Filled", 10)

    async def run():
        assert await algo._close_position(pos, "vwap") is False
        assert pos.hard_stop_id is None and algo.backend.ledger.shares("DIA") == 0
        assert "DIA" not in await algo.backend.owned_positions()
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == [] and len(broker.orders_of("stop")) == 1

    broker.orders.clear()
    algo, pos = _vwap_pos(broker, monkeypatch)
    algo.backend.ledger.add("DIA", 10)
    broker.positions["DIA"]["position"] = 104  # 100 others' + VWAP's 4
    broker.cancel_ends[88] = ("Cancelled", 6)

    async def partly():
        assert await algo._close_position(pos, "vwap") is False
        await algo.backend.aclose()

    asyncio.run(partly())
    assert broker.orders_of("limit", action="SELL") == []
    assert pos.shares == 4 and broker.orders_of("stop")[-1]["quantity"] == 4
    assert algo.backend.ledger.shares("DIA") == 4
    assert algo.daily_pnl == pytest.approx((495.0 - 500.0) * 6)


def _news_pos(broker, monkeypatch, shares=10):
    import news_sentiment_algo as nsa

    import utils.client as client_mod

    monkeypatch.setattr(nsa, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(client_mod, "CANCEL_CONFIRM_SECONDS", 0.05)
    algo = nsa.NewsSentimentAlgo()
    algo.backend.http = broker.client()
    trail = {
        "symbol": "AAPL",
        "action": "SELL",
        "quantity": shares,
        "_kind": "trailing-stop",
        "orderId": 99,
    }
    broker.orders.append(trail)
    broker.positions["AAPL"] = {
        "symbol": "AAPL",
        "position": shares,
        "avgCost": 200.0,
        "marketPrice": 204.0,
    }
    broker.quotes["AAPL"] = {
        "symbol": "AAPL",
        "bid": 203.9,
        "ask": 204.1,
        "last": 204.0,
        "spread_pct": 0.001,
    }
    pos = nsa.ActivePosition(
        "AAPL", shares, 200.0, FAKE_NOW, 204.0, 204.0, True, broker_trail_id=99
    )
    algo.active["AAPL"] = pos
    return algo, pos


def test_news_exit_never_sells_what_its_trail_sold_while_cancelling(broker, monkeypatch):
    algo, pos = _news_pos(broker, monkeypatch)
    broker.cancel_ends[99] = ("Filled", 10)
    broker.positions.clear()

    async def run():
        await algo._exit(pos, "RTH", "bearish news")
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == []
    assert pos.broker_trail_id is None and pos.pending_exit == "bearish news"


def test_news_exit_waits_while_its_trail_cancel_is_unconfirmed(broker, monkeypatch):
    algo, pos = _news_pos(broker, monkeypatch)
    broker.cancel_ends[99] = ("PendingCancel", 0)

    async def run():
        await algo._exit(pos, "RTH", "bearish news")
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == [] and pos.broker_trail_id == 99


def test_news_exit_after_a_partly_filled_trail_sells_only_what_is_left_next_tick(
    broker, monkeypatch
):
    algo, pos = _news_pos(broker, monkeypatch)
    broker.cancel_ends[99] = ("Cancelled", 6)
    broker.positions["AAPL"]["position"] = 4

    async def run():
        await algo._exit(pos, "RTH", "bearish news")  # trail sold 6: nothing sold this tick
        assert broker.orders_of("limit", action="SELL") == [] and pos.shares == 4
        await algo._exit(pos, "RTH", "bearish news")  # the retry sells the 4 left
        await algo.backend.aclose()

    asyncio.run(run())
    assert [o["quantity"] for o in broker.orders_of("limit", action="SELL")] == [4]


def test_news_exit_on_a_shared_symbol_never_counts_the_others_shares(broker, monkeypatch):
    """The account holds 100 more AAPL than news's 10 (another owner). Its trail sold all 10 while
    cancelling: nothing sold, no endless retry, and the next tick books the exit, though the
    account still holds 100. Sold 6 of 10: the retry sells news's 4, not the account's 104."""
    algo, pos = _news_pos(broker, monkeypatch)
    algo.backend.ledger.add("AAPL", 10)
    broker.positions["AAPL"]["position"] = 100
    broker.cancel_ends[99] = ("Filled", 10)

    async def run():
        await algo._exit(pos, "RTH", "bearish news")
        assert pos.broker_trail_id is None and algo.backend.ledger.shares("AAPL") == 0
        await algo._monitor()  # owned positions: news holds none now
        assert "AAPL" not in algo.active
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == []

    broker.orders.clear()
    algo, pos = _news_pos(broker, monkeypatch)
    algo.backend.ledger.add("AAPL", 10)
    broker.positions["AAPL"]["position"] = 104
    broker.cancel_ends[99] = ("Cancelled", 6)

    async def partly():
        await algo._exit(pos, "RTH", "bearish news")
        assert pos.shares == 4 and algo.backend.ledger.shares("AAPL") == 4
        await algo._exit(pos, "RTH", "bearish news")
        await algo.backend.aclose()

    asyncio.run(partly())
    assert [o["quantity"] for o in broker.orders_of("limit", action="SELL")] == [4]


def test_order_flow_exit_waits_while_its_stop_cancel_is_unconfirmed(broker, monkeypatch):
    import utils.client as client_mod

    monkeypatch.setattr(client_mod, "CANCEL_CONFIRM_SECONDS", 0.05)
    _ofi, algo, scalp, _stop = _ofi_scalp(broker, monkeypatch)
    broker.cancel_ends[77] = ("PendingCancel", 0)

    async def run():
        await algo._exit(scalp, 494.0, "stop")
        await algo.backend.aclose()

    asyncio.run(run())
    assert broker.orders_of("limit", action="SELL") == []
    assert algo.active["SPY"].hard_stop_id == 77 and scalp.shares == 10


def test_top_trade_rate_stop_exit_labelled_by_its_fill_when_ib_moved_it_unseen():
    """An adjustable stop IB moved between two position reads fills near break-even: the exit is the
    ladder's break-even stop (or IB's trail), not the initial stop (12-16: 10 of 20 "stop" exits
    filled about +0.2 R)."""
    import top_trade_rate_algo as tt

    def pos(side, adjust_stop, trigger=100.6):
        return tt.ActivePosition(
            symbol="ABC",
            shares=10,
            entry_price=100.0,
            entry_time=FAKE_NOW,
            stop_pct=0.01,
            side=side,
            adjust_trigger=trigger,
            adjust_stop=adjust_stop,
        )

    ladder = pos(1, 100.2)
    assert tt.TopTradeRateAlgo._moved_stop_reason(ladder, 100.21) == "breakeven-stop"
    assert tt.TopTradeRateAlgo._moved_stop_reason(ladder, 99.0) == "stop"  # the initial stop: -1 R
    assert tt.TopTradeRateAlgo._moved_stop_reason(ladder, 98.9) == "stop"  # slipped past it
    short = pos(-1, 99.8, trigger=99.4)
    assert tt.TopTradeRateAlgo._moved_stop_reason(short, 99.79) == "breakeven-stop"
    assert tt.TopTradeRateAlgo._moved_stop_reason(short, 101.0) == "stop"
    assert (
        tt.TopTradeRateAlgo._moved_stop_reason(pos(1, 0.0), 100.3) == "trail"
    )  # IB's trail, no ladder
    assert (
        tt.TopTradeRateAlgo._moved_stop_reason(pos(1, 100.2, trigger=0.0), 100.3) == "stop"
    )  # no adjustable stop
