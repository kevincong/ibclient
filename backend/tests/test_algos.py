"""Strategy-level tests for the trading algos against the mocked backend.

Each test drives an algo's real ``_cycle``/monitor code over MockBroker and
asserts on the orders it placed and the state it kept — entries, protective
stops, ratchets, graduations, gates, and exit accounting.
"""
import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from conftest import bars_for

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
    broker.quotes["TSLA"] = {"symbol": "TSLA", "bid": 101.28, "ask": 101.32,
                             "last": 101.30, "spread_pct": 0.0004}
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
        assert broker.orders_of("stop")[-1]["stop_price"] == round(pos.entry_price, 2)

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
        assert abs(algo.daily_pnl - (exit_px - pos.entry_price) * pos.shares) < 1e-6
        assert "TSLA" in algo.traded_today
        await algo.backend.aclose()

    asyncio.run(run())


def test_vwap_reversion_entry_and_target_exit(broker, monkeypatch):
    """Deep stretch below VWAP with washed-out RSI enters; snap-back to the
    target exits at a bid-crossing limit and starts the cooldown."""
    import vwap_reversion_algo as vr
    fake_now = FAKE_NOW.replace(hour=11)
    monkeypatch.setattr(vr, "now_ny", lambda: fake_now)

    # 30 flat bars at 500, then 25 bars declining ~2.5 pts: z << -2, RSI ~ 0.
    specs = [(9, 30 + i, 500, 500.1, 499.9, 500.0, 10000) for i in range(30)]
    specs += [(10, i, 500 - 0.1 * i, 500 - 0.1 * i + 0.05, 500 - 0.1 * i - 0.1,
               500 - 0.1 * i - 0.05, 10000) for i in range(25)]
    broker.history["SPY"] = bars_for(DAY, specs)
    broker.history["QQQ"] = []
    last = specs[-1][5]
    broker.quotes["SPY"] = {"symbol": "SPY", "bid": last - 0.01, "ask": last + 0.01,
                            "last": last, "spread_pct": 0.00004}

    algo = vr.VwapReversionAlgo()
    algo.backend.http = broker.client()

    async def run():
        await algo._cycle()
        assert "SPY" in algo.active, "stretch entry did not trigger"
        pos = algo.active["SPY"]
        assert pos.shares == int(vr.TARGET_NOTIONAL // pos.entry_price)
        assert pos.stop_price < pos.entry_price < pos.target_price
        assert broker.orders_of("stop")[-1]["stop_price"] == pos.stop_price

        # Snap-back to target -> sell crosses the bid, position closed.
        broker.positions["SPY"]["marketPrice"] = pos.target_price + 0.01
        broker.quotes["SPY"] = {"symbol": "SPY", "bid": pos.target_price,
                                "ask": pos.target_price + 0.02,
                                "last": pos.target_price + 0.01, "spread_pct": 0.00004}
        pos.entry_time = fake_now - timedelta(minutes=5)
        await algo._cycle()
        assert "SPY" not in algo.active, "target exit did not fire"
        sells = broker.orders_of("limit", action="SELL")
        assert sells and sells[-1]["limit_price"] <= pos.target_price
        assert algo.daily_pnl > 0
        assert algo._in_cooldown("SPY")
        await algo.backend.aclose()

    asyncio.run(run())


def test_soxl_hysteresis_gates_and_min_hold(broker, monkeypatch):
    """Hysteresis (strong ROC to enter, weaker to stay), the entry spread gate,
    ask-priced buys, and the minimum-hold deferral of regime flips."""
    import soxl_soxs_momentum_algo as sx
    monkeypatch.setattr(sx, "now_ny", lambda: FAKE_NOW)

    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()

    def set_closes(closes):
        broker.history["SOXL"] = [
            {"date": f"{DAY} 09:{30 + i // 60:02d}:{i % 60:02d}-04:00",
             "open": c, "high": c, "low": c, "close": c, "volume": 100}
            for i, c in enumerate(closes)
        ]

    base = [100 + 0.05 * i for i in range(30)]

    async def run():
        # Strong uptrend enters; a plateau is too weak to enter but keeps a held BULL.
        set_closes(base + [101.5 + 0.25 * i for i in range(6)])
        assert await algo._signal(None) == "BULL"
        set_closes(base + [101.5] * 6)
        assert await algo._signal(None) == "NEUTRAL"
        assert await algo._signal("SOXL") == "BULL"

        # Wide book blocks the entry; tight book buys at ask * (1 + buffer).
        broker.quotes["SOXL"] = {"symbol": "SOXL", "bid": 20.00, "ask": 20.30,
                                 "last": 20.15, "spread_pct": 0.0149}
        await algo._enter("SOXL", "RTH")
        assert not broker.orders_of("limit"), "spread gate failed to block entry"

        broker.quotes["SOXL"] = {"symbol": "SOXL", "bid": 20.10, "ask": 20.12,
                                 "last": 20.11, "spread_pct": 0.001}
        await algo._enter("SOXL", "RTH")
        buys = broker.orders_of("limit", action="BUY")
        assert buys[-1]["limit_price"] == round(20.12 * (1 + sx.QUOTE_BUFFER_PCT), 2)
        assert algo._entry_time is not None

        # A confirmed regime->flat signal is deferred while under the min hold.
        set_closes(base + [101.5, 101.4, 101.2, 101.1, 101.0, 100.9])
        assert await algo._signal("SOXL") in ("NEUTRAL", "BEAR")
        algo._pending_target = None
        algo._pending_count = 0
        broker.orders.clear()
        for _ in range(sx.SIGNAL_CONFIRM_CYCLES):
            await algo._cycle()
        assert not broker.orders_of("limit", action="SELL"), \
            "min-hold failed to defer the regime flip"
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_mini_profit_ladder_and_stall_exit(broker, monkeypatch):
    """Mini-profit protection: at +0.5x stop width, half is sold at the bid and
    the remainder's stop ratchets to breakeven; plus the vol-scaled stall
    time-stop and the spread-gated / ask-priced entry path."""
    import top_trade_rate_algo as tt
    # Pin the clock mid-session: at real 15:55-16:00 ET the monitor would be
    # in its end-of-day flatten window and never reach the ratchet logic.
    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)

    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()

    async def run():
        # +0.9% with a 1.5% stop width (default) clears the 0.5x mini-profit
        # trigger: bank half at the bid, breakeven-stop the remainder.
        pos = tt.ActivePosition(symbol="ABC", shares=7, entry_price=100.0,
                                entry_time=tt.now_ny() - timedelta(minutes=10),
                                last_market_price=100.0, hard_stop_id=50)
        algo.active_positions["ABC"] = pos
        broker.positions["ABC"] = {"symbol": "ABC", "position": 7,
                                   "avgCost": 100.0, "marketPrice": 100.9}
        broker.quotes["ABC"] = {"symbol": "ABC", "bid": 100.88, "ask": 100.92,
                                "last": 100.90, "spread_pct": 0.0004}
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
        assert be_stop["stop_price"] == 100.0 and be_stop["quantity"] == 4
        banked = algo.daily_pnl

        # 50 min old at +0.2% (< 0.4x stop width) and not trailing -> stall exit.
        pos2 = tt.ActivePosition(symbol="XYZ", shares=5, entry_price=50.0,
                                 entry_time=tt.now_ny() - timedelta(minutes=50),
                                 last_market_price=50.1, hard_stop_id=60)
        algo.active_positions["XYZ"] = pos2
        broker.positions["XYZ"] = {"symbol": "XYZ", "position": 5,
                                   "avgCost": 50.0, "marketPrice": 50.1}
        await algo.monitor_positions()
        assert "XYZ" not in algo.active_positions
        assert "XYZ" not in broker.positions
        assert abs(algo.daily_pnl - banked - 0.5) < 1e-6
        # Profitable exit -> short cooldown (re-entry into a continuing trend).
        assert algo._in_cooldown("XYZ")
        expiry = algo.cooldowns["XYZ"]
        assert expiry <= FAKE_NOW + timedelta(minutes=tt.WINNER_COOLDOWN_MINUTES)

        # Entry: wide spread blocks; tight spread buys at the ask with the
        # vol-scaled stop width recorded on the position.
        broker.quotes["DEF"] = {"symbol": "DEF", "bid": 10.00, "ask": 10.10,
                                "last": 10.05, "spread_pct": 0.00995}
        await algo._open_position("DEF", 70, 10.05, 0.012)
        assert "DEF" not in algo.active_positions, "spread gate failed"
        broker.quotes["DEF"] = {"symbol": "DEF", "bid": 10.04, "ask": 10.05,
                                "last": 10.05, "spread_pct": 0.001}
        await algo._open_position("DEF", 70, 10.05, 0.012)
        buys = broker.orders_of("limit", action="BUY")
        assert buys[-1]["limit_price"] == round(10.05 * (1 + tt.QUOTE_BUFFER_PCT), 2)
        def_pos = algo.active_positions["DEF"]
        assert def_pos.stop_pct == 0.012
        entry_stop = broker.orders_of("stop")[-1]
        assert entry_stop["stop_price"] == round(def_pos.entry_price * (1 - 0.012), 2)
        await algo.backend.aclose()

    asyncio.run(run())


def test_top_trade_rate_vol_scaled_brackets():
    """Stop widths clamp to [MIN, MAX] and trail widths scale with stop width."""
    import top_trade_rate_algo as tt

    # Quiet symbol: 1.5 x tiny vol clamps up to the floor; wild one clamps down.
    assert min(max(tt.STOP_VOL_MULT * 0.001, tt.MIN_STOP_PCT), tt.MAX_STOP_PCT) == tt.MIN_STOP_PCT
    assert min(max(tt.STOP_VOL_MULT * 0.05, tt.MIN_STOP_PCT), tt.MAX_STOP_PCT) == tt.MAX_STOP_PCT

    # Trail widths are stop-width multiples: same R-progress, wider trail for
    # the wilder symbol — and both clamp to the absolute bounds.
    quiet = tt.TopTradeRateAlgo._trail_pct_for_profit(0.010, stop_pct=0.010)  # +1x stop
    wild = tt.TopTradeRateAlgo._trail_pct_for_profit(0.025, stop_pct=0.025)   # +1x stop
    assert quiet < wild
    assert tt.TRAIL_MIN_PCT <= quiet <= wild <= tt.TRAIL_MAX_PCT
    # Deep in profit the trail widens, never past the cap.
    deep = tt.TopTradeRateAlgo._trail_pct_for_profit(0.20, stop_pct=0.025)
    assert deep == tt.TRAIL_MAX_PCT
