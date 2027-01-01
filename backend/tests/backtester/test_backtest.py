"""The backtester: simulated time, the market model, the simulated broker and
backend, and whole-algo runs. No IBKR and no real waiting."""

import asyncio
import itertools
import sys
import time as wall
from datetime import date, datetime, timedelta

import pytest
from backtest.bars import DataStore, ny_date
from backtest.sim import report, runner, vclock
from backtest.sim.broker import SimBroker
from backtest.sim.server import SimBackend
from backtest.sim.synth import MarketSim, SimParams
from backtest.sources import fetch

from app.core import clock
from app.core.market_calendar import NY, now_ny

DAY = date(2026, 11, 13)  # a Friday
OPEN = datetime(2026, 11, 13, 9, 30, tzinfo=NY).timestamp()


def make_store(tmp_path, bars_by_symbol) -> DataStore:
    """``bars_by_symbol``: symbol -> [(minute, open, high, low, close, volume)]."""
    store = DataStore(str(tmp_path / "data"))
    for symbol, specs in bars_by_symbol.items():
        store.save(
            symbol,
            [
                {
                    "date": str(datetime.fromtimestamp(OPEN + 60 * m, NY)),
                    "open": o,
                    "high": h,
                    "low": lo,
                    "close": c,
                    "volume": v,
                }
                for m, o, h, lo, c, v in specs
            ],
        )
    return store


def flat(minutes, price, start=0, volume=60000):
    return [(m, price, price, price, price, volume) for m in range(start, start + minutes)]


def make_broker(tmp_path, bars, **params):
    sim = SimParams(**params)
    market = MarketSim(make_store(tmp_path, {"XYZ": bars}), sim)
    return market, SimBroker(market, sim)


def order(**fields):
    return {"symbol": "XYZ", "action": "BUY", "quantity": 100, **fields}


# --- simulated time ---


def test_virtual_loop_skips_sleeps_and_drives_the_clock():
    async def main():
        start = now_ny()
        await asyncio.sleep(3600)
        await asyncio.gather(asyncio.sleep(30), asyncio.sleep(60))
        return start, now_ny(), clock.monotonic()

    began, before = wall.monotonic(), clock.time()
    start, end, mono = vclock.run(main(), OPEN)
    assert wall.monotonic() - began < 2
    assert start == datetime(2026, 11, 13, 9, 30, tzinfo=NY)
    assert (end - start).total_seconds() == pytest.approx(3660, abs=0.01)
    assert mono == pytest.approx(OPEN + 3660, abs=0.01)
    assert abs(clock.time() - before) < 5  # the clock from before is back


def test_virtual_loop_timeouts_fire_in_simulated_time():
    async def main():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.sleep(100), 5)
        return clock.time()

    assert vclock.run(main(), OPEN) == pytest.approx(OPEN + 5, abs=0.01)


# --- market model ---


def test_second_path_honours_each_bar(tmp_path):
    bars = [(0, 100.0, 100.8, 99.6, 100.5, 50000), (1, 100.5, 100.9, 100.1, 100.2, 40000)]
    market = MarketSim(make_store(tmp_path, {"XYZ": bars}), SimParams())
    s = market.series("XYZ", OPEN)
    for k, (_, o, h, lo, c, v) in enumerate(bars):
        path = s.px[k * 60 : k * 60 + 60]
        assert path[0] == o and path[-1] == c
        assert max(path) == h and min(path) == lo
        assert sum(s.vol[k * 60 : k * 60 + 60]) == pytest.approx(v)
    assert all(b < a for b, a in zip(s.bid, s.ask, strict=True))
    assert all(b <= p <= a for b, p, a in zip(s.bid, s.px, s.ask, strict=True))
    assert market.quote("XYZ", OPEN + 120) is None  # past the last bar
    assert market.quote("XYZ", OPEN - 1) is None


def test_thin_names_quote_wider_spreads(tmp_path):
    """The quoted spread grows with 1/sqrt(dollar volume): a $20k-a-minute name
    is quoted far wider than a $20M-a-minute one at the same price, and with
    spread_liq_k=0 the two quote alike (the old model)."""

    def spread(volume, **params):
        market = MarketSim(
            make_store(tmp_path / str(volume), {"XYZ": flat(5, 200.0, volume=volume)}),
            SimParams(**params),
        )
        bid, ask, _ = market.quote("XYZ", OPEN + 30)
        return (ask - bid) / 200.0 * 1e4

    liquid, thin = spread(100_000), spread(100)
    assert liquid < 2.0  # a tick or two (0.5 bps ticks)
    assert 15.0 < thin < 25.0  # 3 x sqrt(1e6 / 20_000) = 21 bps
    assert spread(100, spread_liq_k=0.0) < 2.0


def test_simulation_is_deterministic_per_seed(tmp_path):
    bars = [(m, 50 + m * 0.01, 50.2 + m * 0.01, 49.9, 50.05 + m * 0.01, 9000) for m in range(5)]
    store = make_store(tmp_path, {"XYZ": bars})
    a, b = MarketSim(store, SimParams(seed=7)), MarketSim(store, SimParams(seed=7))
    other = MarketSim(store, SimParams(seed=8))
    t = OPEN + 130
    assert a.series("XYZ", t).px == b.series("XYZ", t).px
    assert a.book("XYZ", t) == b.book("XYZ", t)
    assert a.series("XYZ", t).px != other.series("XYZ", t).px


def test_edge_ties_book_imbalance_to_the_coming_move(tmp_path):
    """edge=1: the book leans the way price is about to go; edge=0: it doesn't."""
    up = [(m, 100 + m, 101 + m, 100 + m, 101 + m, 60000) for m in range(10)]
    store = make_store(tmp_path, {"XYZ": up})

    def mean_lean(edge):
        market = MarketSim(
            store, SimParams(edge=edge, level_noise=0.0, imb_slow=0.0, imb_slow_tick=0.0)
        )
        leans = []
        for i in range(0, 480, 7):
            bids, asks = market.book("XYZ", OPEN + i)
            b, a = sum(s for _, s in bids), sum(s for _, s in asks)
            leans.append((b - a) / (b + a))
        return sum(leans) / len(leans)

    assert mean_lean(1.0) > 0.3
    assert abs(mean_lean(0.0)) < 0.15


def test_book_levels_are_ordered_a_tick_apart(tmp_path):
    market = MarketSim(make_store(tmp_path, {"XYZ": flat(2, 25.0)}), SimParams())
    bids, asks = market.book("XYZ", OPEN + 10, rows=5)
    assert [p for p, _ in bids] == sorted((p for p, _ in bids), reverse=True)
    assert [p for p, _ in asks] == sorted(p for p, _ in asks)
    assert bids[0][0] < asks[0][0]
    assert round(bids[0][0] - bids[1][0], 4) == 0.01
    assert all(size >= 1 for _, size in bids + asks)


def test_history_seconds_are_trading_time(tmp_path):
    """IB counts "3600 S" in trading time: just after the open it reaches back
    into the previous session instead of returning two bars."""
    thursday = flat(60, 20.0, start=-1110)  # 15:00-15:59 the day before
    market = MarketSim(make_store(tmp_path, {"XYZ": thursday + flat(30, 21.0)}), SimParams())
    rows = market.history("XYZ", "1 min", "3600 S", True, OPEN + 90)  # 09:31:30
    assert len(rows) == 60
    assert rows[0]["date"].startswith("2026-11-12 15:02") and rows[0]["close"] == 20.0
    assert rows[-1]["date"].startswith("2026-11-13 09:31") and rows[-1]["close"] == 21.0
    assert len(market.history("XYZ", "1 min", "600 S", True, OPEN + 90)) == 10


def test_history_never_shows_the_future(tmp_path):
    bars = [(m, 10 + m, 10.5 + m, 9.5 + m, 10.2 + m, 1000) for m in range(30)]
    market = MarketSim(make_store(tmp_path, {"XYZ": bars}), SimParams())
    t = OPEN + 10 * 60 + 20  # 09:40:20
    rows = market.history("XYZ", "1 min", "3600 S", True, t)
    assert len(rows) == 11  # ten finished bars and the one forming
    assert rows[9]["close"] == 10.2 + 9  # finished bars are the real ones
    forming = rows[-1]
    assert forming["date"].startswith("2026-11-13 09:40:00")
    assert forming["open"] == 20.0 and forming["volume"] < 1000
    assert 19.5 <= forming["low"] <= forming["high"] <= 20.5

    five = market.history("XYZ", "5 mins", "1 D", True, t)
    assert [r["date"][11:16] for r in five] == ["09:30", "09:35", "09:40"]
    assert five[0]["open"] == 10 and five[0]["close"] == 10.2 + 4
    assert five[0]["high"] == 10.5 + 4 and five[0]["volume"] == 5000

    daily = market.history("XYZ", "1 day", "5 D", True, t)
    assert len(daily) == 1 and daily[0]["date"] == "2026-11-13" and daily[0]["open"] == 10


def test_scanner_ranks_by_recent_dollar_volume(tmp_path):
    store = make_store(
        tmp_path,
        {
            "BIG": flat(10, 50.0, volume=90000),
            "MID": flat(10, 50.0, volume=30000),
            "LATE": flat(5, 50.0, start=20),
        },
    )
    market = MarketSim(store, SimParams())
    assert market.scanner(OPEN + 300, 10) == ["BIG", "MID"]  # LATE has no bars yet
    assert market.scanner(OPEN + 300, 1) == ["BIG"]
    store.write_json(["MID", "LATE"], "scanner", f"{DAY}.json")  # the day's saved list
    assert market.scanner(OPEN + 300, 10) == ["MID"]


# --- broker ---


def test_marketable_limit_fills_at_the_ask_and_pays_commission(tmp_path):
    market, broker = make_broker(tmp_path, flat(5, 100.0))
    _bid, ask, _ = market.quote("XYZ", OPEN + 5)
    o = broker.place(OPEN + 5, type="LMT", limit=ask + 0.05, **order())
    assert (o.status, o.filled) == ("Filled", 100)
    assert ask <= o.avg <= ask + 0.05
    fill = broker.executions[0]
    assert (fill["side"], fill["shares"], fill["commission"]) == ("BOT", 100.0, 1.0)  # $1 minimum
    assert fill["realizedPNL"] is None
    row = broker.position_rows(OPEN + 5)[0]
    assert row["position"] == 100 and row["avgCost"] == pytest.approx(o.avg + 0.01)


def test_commission_scales_per_share_and_is_capped(tmp_path):
    _, broker = make_broker(tmp_path, flat(5, 100.0), depth_scale=100)
    big = broker.place(OPEN + 5, type="MKT", **order(quantity=1000))
    assert big.commission == pytest.approx(5.0)  # $0.005 a share
    _, cheap = make_broker(tmp_path / "b", flat(5, 2.0), depth_scale=100)
    penny = cheap.place(OPEN + 5, type="MKT", **order(quantity=20))
    assert penny.commission == pytest.approx(0.01 * penny.value)  # 1% of the trade's value


def test_tiered_plan_in_the_simulator(tmp_path):
    _, broker = make_broker(tmp_path, flat(5, 100.0), depth_scale=100, fee_plan="tiered")
    small = broker.place(OPEN + 5, type="MKT", **order(quantity=30))
    assert small.commission == pytest.approx(
        0.35 + 0.0032 * 30
    )  # every fill taken as taking liquidity
    big = broker.place(OPEN + 6, type="MKT", **order(quantity=1000))
    assert big.commission == pytest.approx(6.7)


def test_large_order_walks_the_book(tmp_path):
    market, broker = make_broker(tmp_path, flat(5, 100.0), level_noise=0.0, edge=0.0, imb_sigma=0.0)
    _bids, asks = market.book("XYZ", OPEN + 5, rows=10)
    touch_price, touch_size = asks[0]
    o = broker.place(OPEN + 5, type="LMT", limit=touch_price, **order(quantity=touch_size + 50))
    assert o.filled == touch_size and o.status == "Submitted"  # the rest rests at its limit
    swept = broker.place(OPEN + 6, type="MKT", **order(quantity=touch_size + 50))
    assert swept.status == "Filled" and swept.avg > touch_price


def test_resting_limit_fills_only_when_the_touch_crosses_it(tmp_path):
    bars = flat(2, 100.0) + flat(2, 99.0, start=2)
    _market, broker = make_broker(tmp_path, bars)
    o = broker.place(OPEN + 5, type="LMT", limit=99.5, **order())
    assert o.filled == 0 and o.status == "Submitted"
    broker.advance(OPEN + 119)
    assert o.filled == 0
    broker.advance(OPEN + 125)
    assert (o.status, o.avg) == ("Filled", 99.5)  # at its limit, not better


def test_stop_triggers_on_last_and_sells_at_the_bid(tmp_path):
    bars = flat(2, 100.0) + flat(2, 99.0, start=2)
    _market, broker = make_broker(tmp_path, bars)
    broker.place(OPEN + 5, type="MKT", **order())
    stop = broker.place(OPEN + 6, type="STP", stop=99.5, **order(action="SELL"))
    assert stop.status == "PreSubmitted"
    broker.advance(OPEN + 119)
    assert stop.working
    broker.advance(OPEN + 121)
    assert stop.status == "Filled" and stop.avg <= 99.0
    assert "XYZ" not in broker.positions
    trip = broker.trips[0]
    assert trip.exit_type == "STP" and trip.pnl == pytest.approx(
        (stop.avg - broker.executions[0]["price"]) * 100 - 2.0
    )
    assert broker.executions[-1]["realizedPNL"] == pytest.approx(trip.pnl)


def test_trailing_stop_ratchets_and_never_loosens(tmp_path):
    bars = (
        flat(1, 100.0) + flat(1, 104.0, start=1) + flat(1, 103.0, start=2) + flat(1, 101.0, start=3)
    )
    _market, broker = make_broker(tmp_path, bars)
    broker.place(OPEN + 5, type="MKT", **order())
    trail = broker.place(OPEN + 6, type="TRAIL", trail_pct=2.0, **order(action="SELL"))
    assert trail.stop == pytest.approx(98.0)
    broker.advance(OPEN + 70)
    assert trail.stop == pytest.approx(101.92)  # 2% under the 104 high
    broker.advance(OPEN + 130)
    assert trail.stop == pytest.approx(101.92) and trail.working  # 103: no loosening
    broker.advance(OPEN + 190)
    assert trail.status == "Filled"  # 101 is through it


def test_short_stop_and_trail_mirror_the_long_side(tmp_path):
    bars = flat(1, 100.0) + flat(1, 96.0, start=1) + flat(1, 99.0, start=2)
    _market, broker = make_broker(tmp_path, bars)
    broker.place(OPEN + 5, type="MKT", **order(action="SELL"))
    assert broker.positions["XYZ"].qty == -100
    trail = broker.place(OPEN + 6, type="TRAIL", trail_pct=2.0, **order())
    broker.advance(OPEN + 70)
    assert trail.stop == pytest.approx(97.92)
    broker.advance(OPEN + 130)
    assert trail.status == "Filled"
    assert broker.trips[0].side == -1 and broker.trips[0].pnl > 0


def test_orders_only_work_in_the_regular_session_unless_flagged(tmp_path):
    pre = [(m, 100.0, 100.0, 100.0, 100.0, 5000) for m in range(-30, 5)]  # from 09:00
    _market, broker = make_broker(tmp_path, pre)
    rth_only = broker.place(OPEN - 600, type="MKT", **order())
    ext = broker.place(OPEN - 600, type="LMT", limit=101.0, outside_rth=True, **order())
    assert rth_only.filled == 0 and ext.status == "Filled"
    broker.advance(OPEN + 1)
    assert rth_only.status == "Filled"  # queued until the open


def test_day_orders_expire_and_gtc_stops_survive_the_night(tmp_path):
    _, broker = make_broker(tmp_path, flat(5, 100.0))
    day = broker.place(OPEN + 5, type="LMT", limit=90.0, **order())
    gtc = broker.place(OPEN + 5, type="STP", stop=80.0, tif="GTC", **order(action="SELL"))
    broker.advance(OPEN + 86400)
    assert day.status == "Cancelled" and gtc.working


def test_fills_flip_through_flat_and_book_two_trips(tmp_path):
    _market, broker = make_broker(tmp_path, flat(5, 100.0))
    broker.place(OPEN + 5, type="MKT", **order())
    broker.place(OPEN + 6, type="MKT", **order(action="SELL", quantity=150))
    assert broker.positions["XYZ"].qty == -50
    assert len(broker.trips) == 1 and broker.trips[0].side == 1
    (trip, unrealized) = broker.open_trips(OPEN + 7)[0]
    assert trip.side == -1 and abs(unrealized) < 5


# --- the simulated backend, driven through BackendClient ---


def simulate(tmp_path, bars, body, start=OPEN, **params):
    """Run ``body(client, broker)`` on simulated time against the simulated backend."""
    from utils import BackendClient

    market, broker = make_broker(tmp_path, bars, **params)
    backend = SimBackend(market, broker)
    logs = []

    async def main():
        client = BackendClient(logs.append, owner="test")
        await client.http.aclose()
        client.http = backend.client()
        return await body(client, broker)

    return vclock.run(main(), start), logs


def test_quote_depth_and_validation_through_the_client(tmp_path):
    async def body(client, broker):
        quote = await client.quote("XYZ")
        depth = await client.depth("XYZ", 5)
        bad = await client.post("/orders/limit", {"symbol": "XYZ", "action": "HOLD", "quantity": 1})
        unknown = await client.order(999)
        return quote, depth, bad, unknown, await client.market_data_live()

    (quote, depth, bad, unknown, live), logs = simulate(tmp_path, flat(5, 100.0), body, OPEN + 5)
    assert quote["live"] and quote["bid"] < quote["ask"] and quote["data_type"] == "live"
    assert quote["spread_pct"] == pytest.approx((quote["ask"] - quote["bid"]) / 100, rel=0.01)
    assert len(depth["bids"]) == len(depth["asks"]) == 5
    assert bad is None and unknown is None and live
    assert any("HTTP 422" in line for line in logs)


def test_bracket_entry_stop_and_take_profit_reduce_each_other(tmp_path):
    """The top-trade-rate exit design: an adjustable stop plus a half-size
    take-profit in the stop's OCA group (type 2)."""
    bars = (
        flat(1, 100.0) + flat(1, 101.2, start=1) + flat(1, 100.4, start=2) + flat(2, 99.0, start=3)
    )

    async def body(client, broker):
        exits = {
            "oca_type": 2,
            "stop_adjust_trigger_price": 101.0,
            "stop_adjust_stop_price": 100.2,
            "stop_adjust_trailing_amount": 0.5,
        }
        entry = await client.enter_with_stop("XYZ", "BUY", 100, 100.2, 98.5, exits)
        assert entry["filled"] == 100 and entry["native"]
        assert entry["stopOcaGroup"] and not entry["stopOcaGroup"].startswith("bracket-")
        tp = await client.place_limit(
            "XYZ", "SELL", 50, 101.0, wait_fill=False, oca_group=entry["stopOcaGroup"], oca_type=2
        )
        await asyncio.sleep(90)  # 101.2: take-profit fills, the stop becomes a trail
        stop = await client.order(entry["stopOrderId"])
        held = (await client.positions())["XYZ"]["position"]
        await asyncio.sleep(120)  # back under the trail
        return entry, tp, stop, held, await client.positions(), await client.executions()

    (_entry, _tp, stop, held, after, execs), _ = simulate(tmp_path, bars, body, OPEN + 5)
    assert held == 50
    assert stop["orderType"] == "TRAIL" and stop["quantity"] == 50  # shrunk by the take-profit
    assert stop["trailStopPrice"] == pytest.approx(100.7)  # 101.2 high less the $0.50 trail
    assert after == {}
    assert [e["side"] for e in execs] == ["BOT", "SLD", "SLD"]
    assert execs[1]["price"] == 101.0 and execs[2]["price"] <= 100.7
    assert all(e["orderRef"] == "algo:test" for e in execs)


def test_only_an_overnight_entry_s_stop_works_the_next_day(tmp_path):
    """100 on Friday, 90 from Monday's open: a stop at 95 protects only if it is still there."""
    weekend = 3 * 86400

    async def body(client, broker):
        kept = await client.enter_with_stop("XYZ", "BUY", 100, 100.5, 95.0, overnight=True)
        ended = await client.enter_with_stop("XYZ", "BUY", 100, 100.5, 95.0)
        await asyncio.sleep(weekend)
        stops = [await client.order(e["stopOrderId"]) for e in (kept, ended)]
        return [s["status"] for s in stops], (await client.positions())["XYZ"]["position"]

    bars = flat(5, 100.0) + flat(5, 90.0, start=weekend // 60)
    (statuses, held), _ = simulate(tmp_path, bars, body, OPEN + 5)
    assert statuses == ["Filled", "Cancelled"] and held == 100


def test_unfilled_entry_is_cancelled_with_its_stop(tmp_path):
    async def body(client, broker):
        result = await client.enter_with_stop("XYZ", "BUY", 100, 95.0, 94.0)  # far below the ask
        return result, await client.open_orders(), clock.time()

    (result, open_orders, ended), _ = simulate(tmp_path, flat(5, 100.0), body, OPEN + 5)
    assert result["filled"] == 0 and result["stopOrderId"] is None
    assert open_orders == []
    assert ended - (OPEN + 5) >= 20  # waited out the fill window, in simulated time


def test_close_cancels_the_stop_then_sells(tmp_path):
    async def body(client, broker):
        entry = await client.buy_with_stop("XYZ", 100, 100.5, 98.0)
        closed = await client.close_symbol("XYZ")
        return entry, closed, await client.positions(), await client.order(entry["stopOrderId"])

    (_entry, closed, positions, stop), _ = simulate(tmp_path, flat(5, 100.0), body, OPEN + 5)
    assert closed and positions == {} and stop["status"] == "Cancelled"


def test_positions_price_lags_like_ibs_portfolio(tmp_path):
    bars = flat(1, 100.0) + flat(3, 102.0, start=1)

    async def body(client, broker):
        await client.fill_limit("XYZ", "BUY", 10, 100.5)
        await asyncio.sleep(64)  # 09:31:10: price is 102, the portfolio hasn't refreshed
        stale = (await client.positions())["XYZ"]["marketPrice"]
        await asyncio.sleep(60)
        return stale, (await client.positions())["XYZ"]["marketPrice"]

    (stale, fresh), _ = simulate(tmp_path, bars, body, OPEN + 5, portfolio_refresh=120.0)
    assert stale == 100.0 and fresh == 102.0


# --- whole runs ---


@pytest.fixture
def generated(tmp_path):
    store = DataStore(str(tmp_path / "gen"))
    fetch.generate(store, ["AAA", "BBB", "CCC", "DDD"], 2, DAY, seed=3, say=lambda _: None)
    return store


def day_task(store, algo="top_trade_rate", **extra):
    (label, start, end) = runner.windows(store, DAY, DAY, _hours(), False)[0]
    return {
        "algo": algo,
        "data_dir": store.root,
        "label": label,
        "start": start,
        "end": end,
    } | extra


def _hours():
    from datetime import time

    return time(9, 25), time(16, 5)


def test_top_trade_rate_runs_a_day_and_is_reproducible(generated, monkeypatch):
    import top_trade_rate_algo as tt

    from utils import run_logger

    # Drop conftest's stubs: the run keeps the algo's files in its own folder
    # and its journal is part of the result.
    monkeypatch.undo()
    log_dir = run_logger.LOG_DIR
    began = wall.monotonic()
    first = runner.run_window(day_task(generated))
    assert wall.monotonic() - began < 60
    assert first["error"] is None
    assert first["trades"], "a full day should trade"
    assert first["open"] == []  # flattened before the close
    assert all(t["ref"] == "algo:top_trade_rate" for t in first["trades"])
    # The algo journaled its own view of the same trades.
    assert len(first["journal"]) == len(first["trades"])
    assert {"r_multiple", "imbalance", "net_pnl"} <= set(first["journal"][0])
    journal_net = sum(float(r["net_pnl"]) for r in first["journal"])
    assert journal_net == pytest.approx(sum(t["pnl"] for t in first["trades"]), abs=0.05)
    # Nothing leaked: the algo's state folder and clock are restored.
    assert log_dir == run_logger.LOG_DIR
    assert abs(clock.time() - wall.time()) < 5

    again = runner.run_window(day_task(generated))
    assert again["trades"] == first["trades"]

    summary = report.summarize(first["trades"], first["open"])
    assert summary["trades"] == len(first["trades"])
    assert summary["net_pnl"] == pytest.approx(sum(t["pnl"] for t in first["trades"]), abs=0.01)
    assert "trades" in report.format_summary(summary)
    assert tt.NATIVE_EXITS is True


def test_overrides_change_the_run_and_are_restored(generated):
    import top_trade_rate_algo as tt

    before = tt.ENTER_IMBALANCE
    never = runner.run_window(
        day_task(generated, overrides={"ENTER_IMBALANCE": 2.0, "sim.edge": 0.3})
    )
    assert before == tt.ENTER_IMBALANCE
    assert never["error"] is None
    assert never["trades"] == []  # an imbalance can't reach 2

    with pytest.raises(ValueError, match="did you mean ENTER_IMBALANCE"):
        runner.run_window(day_task(generated, overrides={"ENTER_IMBALANC": 1}))
    with pytest.raises(ValueError, match="unknown simulation parameter"):
        runner.run_window(day_task(generated, overrides={"sim.egde": 1}))


def test_the_simulated_account_is_paper_unless_asked(generated, tmp_path):
    """The simulated /health named no mode, and top trade rate treats an unknown mode as live:
    every backtest applied its live-only daily loss limit, which the paper algo never does."""
    paper = runner.run_window(day_task(generated, out_dir=str(tmp_path / "paper")))
    live = runner.run_window(
        day_task(generated, overrides={"sim.mode": "live_trading"}, out_dir=str(tmp_path / "live"))
    )
    assert paper["error"] is None and live["error"] is None
    assert (
        "account mode paper_trading: daily loss limit off"
        in (tmp_path / "paper/algo.log").read_text()
    )
    assert (
        "account mode live_trading: daily loss limit on" in (tmp_path / "live/algo.log").read_text()
    )


def test_opening_range_breakout_runs(tmp_path):
    store = DataStore(str(tmp_path / "gen"))
    symbols = ["TSLA", "NVDA", "AMD", "META", "QQQ", "SPY"]
    fetch.generate(store, symbols, 1, DAY, seed=5, say=lambda _: None)
    result = runner.run_window(day_task(store, "orb"))
    assert result["error"] is None and result["open"] == []
    assert result["requests"] > 100


def test_windows_follow_the_data_and_the_calendar(generated):
    from datetime import time

    hours = (time(9, 25), time(16, 5))
    per_day = runner.windows(generated, date.min, date.max, hours, False)
    assert [label for label, _, _ in per_day] == ["2026-11-12", "2026-11-13"]
    (label, start, end) = runner.windows(generated, date.min, date.max, hours, True)[0]
    assert label == "2026-11-12..2026-11-13"
    assert end - start == timedelta(days=1, hours=6, minutes=40).total_seconds()
    assert runner.windows(generated, date(2027, 1, 1), date.max, hours, False) == []


def test_continuous_runs_say_hours_dont_confine_the_days(generated, capsys):
    from types import SimpleNamespace

    from backtest.__main__ import _tasks

    def args(algo, continuous=False):
        return SimpleNamespace(
            data=generated.root, start=None, end=None, algo=algo,
            continuous=continuous, hours="09:30-16:00",
        )  # fmt: skip

    _tasks(args("top_trade_rate"), [{}], None)
    assert "continuous run" not in capsys.readouterr().err
    _tasks(args("soxl_soxs"), [{}], None)  # multi-day algos are always continuous
    err = capsys.readouterr().err
    assert "--hours 09:30-16:00 sets only the first day's start" in err
    assert "--ext" in err


def test_report_statistics():
    def trade(pnl, exit_time, side="long", exit_type="STP"):
        return {
            "symbol": "X", "side": side, "pnl": pnl, "fees": 2.0, "minutes": 10.0,
            "exit_time": exit_time, "exit_type": exit_type,
        }  # fmt: skip

    trades = [
        trade(30.0, "2026-11-12T15:00:00+00:00"),
        trade(-10.0, "2026-11-12T16:00:00+00:00", side="short"),
        trade(-25.0, "2026-11-13T15:00:00+00:00"),
        trade(15.0, "2026-11-13T16:00:00+00:00", exit_type="TRAIL"),
    ]
    s = report.summarize(trades)
    assert (s["trades"], s["win_rate"], s["net_pnl"], s["fees"]) == (4, 0.5, 10.0, 8.0)
    assert s["profit_factor"] == pytest.approx(45 / 35, abs=0.01)
    assert s["max_drawdown"] == 35.0
    assert s["daily_pnl"] == {"2026-11-12": 20.0, "2026-11-13": -10.0}
    assert s["short"] == {"trades": 1, "pnl": -10.0}
    assert s["exits"]["TRAIL"] == {"trades": 1, "pnl": 15.0}
    empty = report.summarize([])
    assert empty["trades"] == 0 and empty["win_rate"] is None


# --- the history endpoint's `end` (used by `fetch` to page back) ---


def test_history_end_is_converted_for_ib():
    from app.core.errors import BadRequestError
    from app.services.market.market_service import _ib_end

    assert _ib_end(None) == ""
    assert _ib_end("2026-11-13") == "20261114-04:59:59"  # end of the New York day, in UTC
    assert _ib_end("2026-07-01T16:00:00") == "20260701-20:00:00"
    assert _ib_end("2026-11-13T16:00:00+00:00") == "20261113-16:00:00"
    with pytest.raises(BadRequestError):
        _ib_end("yesterday")


def test_history_route_passes_end_through(monkeypatch):
    from app.services.market.market_service import market_service
    from tests.conftest import api_request

    seen = {}

    async def get_history(
        symbol, bar_size, duration, use_rth, end=None, adjusted=False, index=None, quotes=False
    ):
        seen.update(symbol=symbol, bar_size=bar_size, end=end)
        return []

    monkeypatch.setattr(market_service, "get_history", get_history)
    r = api_request("GET", "/market/history/spy", params={"bar_size": "1 min", "end": "2026-11-06"})
    assert r.status_code == 200
    assert seen == {"symbol": "SPY", "bar_size": "1 min", "end": "2026-11-06"}


def test_fetch_pages_back_and_saves_scanner_and_contracts(tmp_path):
    import httpx

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, dict(request.url.params)
        calls.append((path, params))

        def ok(data):
            return httpx.Response(200, json={"success": True, "data": data})

        if path.startswith("/watchlist/"):
            return ok({"symbols": ["NVDA", "AMD"] if "top" in path else ["AMD", "TSLA"]})
        if path.startswith("/market/contract/"):
            return ok({"symbol": path.rsplit("/", 1)[1], "stockType": "ETF"})
        if path == "/market/history/BAD":
            return httpx.Response(503, json={"success": False, "detail": "no data"})
        if params["bar_size"] == "1 day":
            return ok(
                [{"date": "2026-11-12", "open": 1, "high": 2, "low": 1, "close": 2, "volume": 9}]
            )
        # Two pages: the week of the 9th, then (end = the day before it) the 2nd.
        day = "2026-11-02" if params.get("end") else "2026-11-09"
        return ok(
            [
                {
                    "date": f"{day} 09:3{m}:00-05:00",
                    "open": 5,
                    "high": 6,
                    "low": 4,
                    "close": 5,
                    "volume": 10,
                }
                for m in range(3)
            ]
        )

    store = DataStore(str(tmp_path / "fetched"))
    said = []
    fetch.fetch(
        store, "http://backend", ["nvda", "BAD"], days=10, daily="1 Y", scanner=True,
        say=said.append, transport=httpx.MockTransport(handler),
    )  # fmt: skip
    assert store.symbols() == ["AMD", "NVDA", "TSLA"]
    assert [str(d) for d in store.days(["NVDA"])] == ["2026-11-02", "2026-11-09"]
    assert len(store.bars("NVDA")) == 6 and len(store.bars("NVDA", "1day")) == 1
    paged = [p for path, p in calls if path == "/market/history/NVDA" and p["bar_size"] == "1 min"]
    assert [p.get("end") for p in paged] == [None, "2026-11-08"]
    assert all(p["use_rth"] == "true" and p["duration"] == "5 D" for p in paged)
    assert store.contract("NVDA")["stockType"] == "ETF"
    assert store.contract("ZZZ")["stockType"] == "COMMON"  # default for an unknown symbol
    saved = store.scanner(datetime.now(NY).date())
    assert saved == ["NVDA", "AMD", "TSLA"]
    assert any(line.startswith("BAD: no data") for line in said)
    daily = [p for path, p in calls if path == "/market/history/NVDA" and p["bar_size"] == "1 day"]
    assert "adjusted" not in daily[0]


def test_fetch_adjusted_asks_for_dividend_adjusted_daily_bars(tmp_path):
    import httpx

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        calls.append(params)
        rows = [{"date": "2026-11-12", "open": 1, "high": 2, "low": 1, "close": 2, "volume": 9}]
        if params.get("bar_size") == "1 min":
            rows = []
        return httpx.Response(200, json={"success": True, "data": rows})

    store = DataStore(str(tmp_path / "adj"))
    fetch.fetch(
        store, "http://backend", ["BIL"], days=1, daily="15 Y", adjusted=True,
        say=lambda *_: None, transport=httpx.MockTransport(handler),
    )  # fmt: skip
    daily = [p for p in calls if p.get("bar_size") == "1 day"]
    assert daily == [
        {"bar_size": "1 day", "duration": "15 Y", "use_rth": "true", "adjusted": "true"}
    ]
    assert len(store.bars("BIL", "1day")) == 1


def _daily_handler(calls, answers):
    """A backend whose daily answer depends on the duration asked: ``answers`` maps a
    duration to "bars", "empty" or "error" (anything unlisted: empty)."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if params.get("bar_size") != "1 day":
            return httpx.Response(200, json={"success": True, "data": []})
        calls.append(params["duration"])
        answer = answers.get(params["duration"], "empty")
        if answer == "error":
            return httpx.Response(504, json={"success": False, "detail": "IB timeout"})
        rows = [{"date": "2026-11-12", "open": 1, "high": 2, "low": 1, "close": 2, "volume": 9}]
        return httpx.Response(200, json={"success": True, "data": rows if answer == "bars" else []})

    return handler


@pytest.mark.parametrize(
    ("asked", "answers", "expect_calls", "saved"),
    [
        # a new listing: IB has nothing over a span reaching before its history starts
        ("1 Y", {"1 M": "bars"}, ["1 Y", "6 M", "3 M", "1 M"], True),
        ("3 M", {"2 W": "bars"}, ["3 M", "1 M", "2 W"], True),
        # a backend error is not "no bars": no shorter asks, the symbol is reported
        ("1 Y", {"1 Y": "error", "1 M": "bars"}, ["1 Y"], False),
        # nothing over any span
        ("1 Y", {}, ["1 Y", "6 M", "3 M", "1 M", "2 W"], False),
        ("2 W", {}, ["2 W"], False),
        ("1 Y", {"1 Y": "bars"}, ["1 Y"], True),
    ],
)
def test_fetch_daily_asks_shorter_spans_for_a_new_listing(
    tmp_path, asked, answers, expect_calls, saved
):
    import httpx

    calls, said = [], []
    store = DataStore(str(tmp_path / "d"))
    incomplete = fetch.fetch(
        store, "http://backend", ["CLBK"], days=0, daily=asked,
        say=said.append, transport=httpx.MockTransport(_daily_handler(calls, answers)),
    )  # fmt: skip
    assert calls == expect_calls
    assert (len(store.bars("CLBK", "1day")) == 1) is saved
    assert any("daily bars failed" in line for line in incomplete) is not saved


def _lean_persistence(tmp_path, price, lag=120):
    """Correlation of the simulated book's lean with itself ``lag`` seconds on."""
    flat = [(m, price, price + 0.02, price - 0.02, price, 60000) for m in range(60)]
    store = make_store(tmp_path, {"XYZ": flat})
    market = MarketSim(store, SimParams(edge=0.0))
    series = market.series("XYZ", OPEN)
    xs = series.imb[: 3600 - lag]
    ys = series.imb[lag:3600]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    return cov / (sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys)) ** 0.5


def test_tick_constrained_books_lean_one_way_for_minutes(tmp_path):
    """Recorded books of low-priced stocks stand on one side for minutes;
    high-priced ones forget within seconds. The simulator follows the tick's
    size against the price."""
    assert _lean_persistence(tmp_path / "cheap", 10.0) > 0.4  # a cent = 10 bps
    assert _lean_persistence(tmp_path / "dear", 500.0) < 0.35  # a cent = 0.2 bps


def test_penny_wide_quote_holds_still_between_trade_throughs(tmp_path):
    """Last bounces between the bid and the ask of a penny-wide stock; the
    quote itself must not move with every print."""
    quiet = [(m, 10.00, 10.01, 10.00, 10.01, 60000) for m in range(30)]
    store = make_store(tmp_path, {"XYZ": quiet})
    series = MarketSim(store, SimParams()).series("XYZ", OPEN)
    mids = [(b + a) / 2 for b, a in zip(series.bid, series.ask, strict=True)]
    moves = sum(1 for a, b in itertools.pairwise(mids) if a != b)
    assert moves / len(mids) < 0.02
    assert all(b <= p <= a for p, b, a in zip(series.px, series.bid, series.ask, strict=True))


def test_quote_hold_lets_a_multi_tick_quote_follow_the_last(tmp_path):
    """sim.quote_hold < 1 re-centres an unconstrained name's quote sooner (the
    real mid moves in ~half the seconds); the default is today's quote exactly,
    and a penny-wide (tick-constrained) name keeps holding still."""
    busy = [
        (m, 300.0 + m * 0.05, 300.6 + m * 0.05, 299.6 + m * 0.05, 300.1 + m * 0.05, 80000)
        for m in range(30)
    ]
    quiet = [(m, 10.00, 10.01, 10.00, 10.01, 60000) for m in range(30)]
    store = make_store(tmp_path, {"BIG": busy, "XYZ": quiet})

    def moves(symbol, **params):
        series = MarketSim(store, SimParams(**params)).series(symbol, OPEN)
        mids = [(b + a) / 2 for b, a in zip(series.bid, series.ask, strict=True)]
        return sum(1 for a, b in itertools.pairwise(mids) if a != b) / len(mids), series

    default, d_series = moves("BIG")
    same, s_series = moves("BIG", quote_hold=1.0)
    assert same == default and s_series.bid == d_series.bid  # 1.0 = today's behaviour
    looser, series = moves("BIG", quote_hold=0.25)
    assert looser > default * 1.3
    assert all(b <= p <= a for p, b, a in zip(series.px, series.bid, series.ask, strict=True))
    assert moves("XYZ", quote_hold=0.25)[0] < 0.02  # constrained: unchanged


def test_path_wiggle_moves_an_unconstrained_mid_more_and_keeps_the_bars(tmp_path):
    """sim.path_wiggle > 0.1 adds within-bar movement to names that aren't
    tick-constrained only; 0.1 is today's path, and every second stays inside
    its bar's range (the bars themselves never change)."""
    busy = [
        (m, 300.0 + m * 0.05, 300.6 + m * 0.05, 299.6 + m * 0.05, 300.1 + m * 0.05, 80000)
        for m in range(30)
    ]
    quiet = [(m, 10.00, 10.01, 10.00, 10.01, 60000) for m in range(30)]
    store = make_store(tmp_path, {"BIG": busy, "XYZ": quiet})

    def vol(symbol, **params):
        series = MarketSim(store, SimParams(**params)).series(symbol, OPEN)
        return sum(abs(b - a) for a, b in itertools.pairwise(series.px)), series

    base, b_series = vol("BIG")
    assert vol("BIG", path_wiggle=0.1)[1].px == b_series.px
    more, series = vol("BIG", path_wiggle=0.25)
    assert more > base * 1.2
    for m, (_, _o, h, lo, _c, _) in enumerate(busy):
        assert all(lo - 1e-9 <= p <= h + 1e-9 for p in series.px[m * 60 : (m + 1) * 60])
    assert vol("XYZ", path_wiggle=0.25)[1].px == vol("XYZ")[1].px  # constrained: unchanged


def test_fetch_index_saves_daily_bars_only(tmp_path):
    import httpx

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, dict(request.url.params)))
        rows = [
            {"date": "2026-11-12", "open": 17, "high": 18, "low": 16, "close": 17.5, "volume": 0}
        ]
        return httpx.Response(200, json={"success": True, "data": rows})

    store = DataStore(str(tmp_path / "vix"))
    said = []
    fetch.fetch(
        store, "http://backend", [], days=1, daily="20 Y", indexes=["vix", "VIX3M"],
        say=said.append, transport=httpx.MockTransport(handler),
    )  # fmt: skip
    assert [c for c in calls if c[0].startswith("/market/history")] == [
        (f"/market/history/{s}", {"bar_size": "1 day", "duration": "20 Y", "use_rth": "true", "index": "CBOE"})
        for s in ("VIX", "VIX3M")
    ]  # fmt: skip
    assert not any(c[0].startswith("/market/contract") for c in calls)  # no stock facts
    assert store.bars("VIX", "1day")[0].close == 17.5 and not store.bars("VIX")
    calls.clear()
    fetch.fetch(
        store, "http://backend", [], days=1, indexes=["VIX"], say=said.append,
        transport=httpx.MockTransport(handler),
    )  # fmt: skip
    assert not calls and "needs --daily" in said[-1]


def test_fetch_steps_over_an_empty_page_instead_of_ending_the_symbol(tmp_path, monkeypatch):
    """2026-11-26: one empty answer from IB ended SOXS at 2026-07-08 and
    silently dropped 8 months. An empty page is asked again, then the end
    steps back a week; only a run of empty weeks ends the symbol."""
    import httpx

    monkeypatch.setattr(fetch, "RETRY_PAUSE", 0.0)
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.url.path.startswith("/market/contract/"):
            return httpx.Response(200, json={"success": True, "data": {}})
        end = params.get("end")
        asked.append(end)
        if end == "2026-11-08":  # a hole: this page never answers
            return httpx.Response(200, json={"success": True, "data": []})
        day = {None: "2026-11-09", "2026-11-01": "2026-10-26", "2026-10-25": "2026-10-19"}.get(end)
        bars = [] if day is None else [
            {"date": f"{day} 09:30:00-05:00", "open": 5, "high": 6, "low": 4, "close": 5, "volume": 1}
        ]  # fmt: skip
        return httpx.Response(200, json={"success": True, "data": bars})

    store = DataStore(str(tmp_path / "f"))
    said = []
    fetch.fetch(
        store, "http://b", ["SOXS"], days=15, say=said.append,
        transport=httpx.MockTransport(handler),
    )  # fmt: skip
    assert [str(d) for d in store.days(["SOXS"])] == ["2026-10-19", "2026-10-26", "2026-11-09"]
    assert asked[:4] == [None, "2026-11-08", "2026-11-08", "2026-11-08"]  # asked again twice
    assert "2026-11-01" in asked and any("trying up to 2026-11-01" in s for s in said)


def test_fetch_gives_up_after_a_run_of_empty_weeks(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setattr(fetch, "RETRY_PAUSE", 0.0)
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/market/contract/"):
            return httpx.Response(200, json={"success": True, "data": {}})
        asked.append(dict(request.url.params).get("end"))
        return httpx.Response(200, json={"success": True, "data": []})

    said = []
    fetch.fetch(
        DataStore(str(tmp_path / "f")), "http://b", ["NEW"], days=100, say=said.append,
        transport=httpx.MockTransport(handler),
    )  # fmt: skip
    assert len(asked) == (fetch.EMPTY_RETRIES + 1) * (fetch.EMPTY_STEPS + 1)
    assert any(s.startswith("NEW: no more bars") for s in said)


def test_fetch_stops_on_a_backend_error_instead_of_leaving_a_hole(tmp_path, monkeypatch):
    """A 504 (IB's history farm didn't answer) is not "no bars up to here": stepping a week
    back over it left a hole in the saved bars. Asked again, then the symbol stops there;
    a re-run goes on from it. A transient error asked again just goes on."""
    import httpx

    monkeypatch.setattr(fetch, "RETRY_PAUSE", 0.0)
    asked = []
    flaky = iter([True])  # the first ask for 2026-10-25 fails once

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/market/contract/"):
            return httpx.Response(200, json={"success": True, "data": {}})
        end = dict(request.url.params).get("end")
        asked.append(end)
        timeout = {"success": False, "detail": "IBKR did not answer historical data for X"}
        if end == "2026-10-18" or (end == "2026-10-25" and next(flaky, False)):
            return httpx.Response(504, json=timeout)
        day = {None: "2026-11-09", "2026-11-08": "2026-10-26", "2026-10-25": "2026-10-19"}[end]
        bars = [
            {
                "date": f"{day} 09:30:00-05:00",
                "open": 5,
                "high": 6,
                "low": 4,
                "close": 5,
                "volume": 1,
            }
        ]
        return httpx.Response(200, json={"success": True, "data": bars})

    store, said = DataStore(str(tmp_path / "f")), []
    incomplete = fetch.fetch(
        store, "http://b", ["SOXL"], days=25, say=said.append,
        transport=httpx.MockTransport(handler),
    )  # fmt: skip
    assert [str(d) for d in store.days(["SOXL"])] == ["2026-10-19", "2026-10-26", "2026-11-09"]
    assert asked.count("2026-10-18") == fetch.EMPTY_RETRIES + 1
    assert "2026-10-11" not in asked, "stepped back over the error: a hole"
    assert any("stopped at 2026-10-18" in s for s in said)
    # the caller learns it stopped early, with the arguments that resume it from there
    # (3 pages of 5 trading days were stored: 10 of the 25 are left)
    assert incomplete == [
        "SOXL: 1-minute bars stopped at 2026-10-18; resume: --symbols SOXL --end 2026-10-18 --days 10"
    ]


def test_fetch_asks_quotes_again_and_reports_a_page_left_without_them(tmp_path, monkeypatch):
    """12-14: one IB timeout on a page's BID_ASK request left 5 days of TLT minutes with trades
    but no quotes, said only in the log, and the fetch exited 0. A failed quote request is asked
    again (a transient timeout then fills the page); one that keeps failing is INCOMPLETE with
    the arguments that refill that page."""
    import httpx

    monkeypatch.setattr(fetch, "RETRY_PAUSE", 0.0)
    quote_asks: dict = {}
    flaky = iter([True])  # the first quote ask of the newest page fails once

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/market/contract/"):
            return httpx.Response(200, json={"success": True, "data": {}})
        params = dict(request.url.params)
        end = params.get("end")
        day = {None: "2026-11-09", "2026-11-08": "2026-10-26"}.get(end)
        if day is None:
            return httpx.Response(200, json={"success": True, "data": []})
        if "quotes" in params:
            quote_asks[end] = quote_asks.get(end, 0) + 1
            timeout = {"success": False, "detail": "IBKR did not answer historical data for X"}
            if end == "2026-11-08" or (end is None and next(flaky, False)):
                return httpx.Response(504, json=timeout)
        bar = {
            "date": f"{day} 09:30:00-05:00",
            "open": 5,
            "high": 6,
            "low": 4,
            "close": 5,
            "volume": 1,
        }
        return httpx.Response(200, json={"success": True, "data": [bar]})

    store, said = DataStore(str(tmp_path / "f")), []
    incomplete = fetch.fetch(
        store, "http://b", ["TLT"], days=10, quotes=True, say=said.append,
        transport=httpx.MockTransport(handler),
    )  # fmt: skip
    assert quote_asks == {None: 2, "2026-11-08": fetch.EMPTY_RETRIES + 1}
    assert [str(ny_date(b.ts)) for b in store.raw("TLT", "1min_bidask")] == ["2026-11-09"]
    assert incomplete == [
        "TLT: no quotes for the 5 trading days to 2026-11-08; "
        "refill: --symbols TLT --end 2026-11-08 --days 5 --quotes"
    ]


def test_fetch_cli_resumes_from_end_and_fails_when_a_symbol_stopped(monkeypatch, tmp_path, capsys):
    """12-12: a 10-year fetch stopped on one IB timeout said "re-run to go on" but exited 0, and a
    re-run could only start again from today. `--end` resumes it; a stopped symbol exits 1."""
    import backtest.__main__ as cli

    seen = []

    def fake(store, backend, symbols, days, **kw):
        seen.append(kw.get("end"))
        return (
            ["QQQ: 1-minute bars stopped at 2016-11-24; resume: ..."]
            if kw.get("end") is None
            else []
        )

    monkeypatch.setattr(cli.fetch, "fetch", fake)
    base = ["backtest", "fetch", "--data", str(tmp_path), "--symbols", "QQQ"]
    monkeypatch.setattr(sys, "argv", base)
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert stop.value.code == 1
    assert "INCOMPLETE" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", [*base, "--end", "2016-11-24"])
    cli.main()
    assert seen[-1] == date(2016, 11, 24)
    monkeypatch.setattr(sys, "argv", [*base, "--end", "11/24/2016"])
    with pytest.raises(SystemExit, match="YYYY-MM-DD"):
        cli.main()


def test_fetch_saves_pages_in_batches_not_one_write_per_page(tmp_path, monkeypatch):
    """store.save rewrites the symbol's whole file: once per 5-day page, a 10-year fetch spent
    most of its time rewriting (12-12: 12 s a save at 3,000 days held). Pages are saved
    SAVE_EVERY_PAGES at a time and at the symbol's end, every page still stored."""
    import httpx

    pages = 25
    ends = [None] + [str(date(2026, 11, 30) - timedelta(days=7 * i + 1)) for i in range(pages - 1)]
    day_of = {e: str(date(2026, 11, 30) - timedelta(days=7 * i)) for i, e in enumerate(ends)}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/market/contract/"):
            return httpx.Response(200, json={"success": True, "data": {}})
        day = day_of[dict(request.url.params).get("end")]
        bar = {
            "date": f"{day} 09:30:00-05:00",
            "open": 5,
            "high": 6,
            "low": 4,
            "close": 5,
            "volume": 1,
        }
        return httpx.Response(200, json={"success": True, "data": [bar]})

    store, saves = DataStore(str(tmp_path / "f")), []
    real = store.save
    monkeypatch.setattr(
        store, "save", lambda sym, rows, kind="1min": saves.append(kind) or real(sym, rows, kind)
    )
    fetch.fetch(
        store, "http://b", ["SPY"], days=pages * fetch.CHUNK_DAYS, quotes=True, say=lambda s: None,
        transport=httpx.MockTransport(handler),
    )  # fmt: skip
    assert saves.count("1min") == saves.count("1min_bidask") == 2  # page 20 and the end
    assert len(store.days(["SPY"])) == pages
    assert len(store.bars("SPY", "1min_bidask")) == pages


def test_fetch_days_zero_means_daily_bars_only(monkeypatch, tmp_path):
    """`--days 0 --daily ...` must not walk back through 20 days of 1-minute bars: 0 was
    read as "not given" (`args.days or 20`), costing ~25 s of IB pacing per delisted name."""
    import backtest.__main__ as cli

    seen = []
    monkeypatch.setattr(
        cli.fetch, "fetch", lambda store, backend, symbols, days, **kw: seen.append(days)
    )
    for argv, want in (
        (["--days", "0", "--daily", "1 Y"], 0),
        (["--daily", "1 Y"], 20),
        (["--days", "3"], 3),
    ):
        monkeypatch.setattr(
            sys, "argv", ["backtest", "fetch", "--data", str(tmp_path), "--symbols", "SPY", *argv]
        )
        cli.main()
        assert seen[-1] == want, argv


def test_env_ib_pricing_reaches_the_algos_cost_logic_and_is_restored(generated, monkeypatch):
    """costs.PLAN is read when app.core.orders.costs is first imported, before a run's env is set:
    the runner sets it for the run (12-03: env.IB_PRICING=tiered left the algo on Fixed)."""
    from app.core.orders import costs

    seen = []
    real = costs.commission

    def spy(shares, price=None, *, plan=None, liquidity="remove"):
        if plan is None:
            seen.append(costs.PLAN)
        return real(shares, price, plan=plan, liquidity=liquidity)

    monkeypatch.setattr(costs, "commission", spy)
    shipped_plan = costs.PLAN
    runner.run_window(
        day_task(generated, overrides={"env.IB_PRICING": "tiered", "sim.fee_plan": "fixed"})
    )
    assert seen and set(seen) == {"tiered"}  # the algo's own fee logic ran at Tiered
    assert shipped_plan == costs._plan() and costs.PLAN is shipped_plan
    seen.clear()
    runner.run_window(day_task(generated))
    assert seen and set(seen) == {shipped_plan}


def test_a_run_and_a_sweep_record_the_settings_they_ran_under(generated, monkeypatch, tmp_path):
    """summary.json / sweep.json carry every simulation parameter as it ran (defaults included),
    the plan billed and the one the algo assumed, and where spreads, books and scans came from:
    a later change of a default (say sim.edge) must not make an old result read differently."""
    import json

    import backtest.__main__ as cli
    from backtest.sim.synth import SimParams

    def fake_run_many(tasks, jobs, progress):
        out = []
        for task in tasks:
            r = {"combo": task["combo"], "label": task["label"], "trades": [], "open": []}
            out.append(r | {"journal": [], "error": None})
            progress(out[-1])
        return out

    monkeypatch.setattr(cli.runner, "run_many", fake_run_many)
    bars = generated.bars("AAA")[:3]
    generated.save(
        "AAA",
        [
            {
                "ts": b.ts,
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "volume": 0,
            }
            for b in bars
        ],
        kind="1min_bidask",
    )
    base = ["backtest", "--data", generated.root, "--from", str(DAY), "--to", str(DAY)]

    run_out = tmp_path / "run"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            base[0],
            "run",
            "top_trade_rate",
            *base[1:],
            "--out",
            str(run_out),
            "--set",
            "sim.edge=0.25",
            "--set",
            "env.IB_PRICING=tiered",
            "--set",
            "sim.fee_plan=fixed",
        ],
    )
    cli.main()
    s = json.loads((run_out / "summary.json").read_text())["settings"]
    assert s["sim"]["edge"] == 0.25
    assert s["sim"]["latency"] == SimParams().latency  # a default, written out
    assert set(s["sim"]) == SimParams.names()
    assert s["fees"] == {"billed": "fixed", "algo_assumes": "tiered", "liquidity": "n/a (fixed)"}
    assert s["spreads"]["symbols"] == 4 and s["spreads"]["with_real_quotes"] == 1
    assert s["books"].startswith("synthetic") and s["data"] == generated.root

    sweep_out = tmp_path / "sweep"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            base[0],
            "sweep",
            "top_trade_rate",
            *base[1:],
            "--out",
            str(sweep_out),
            "--grid",
            "sim.edge=0,0.2",
            "--set",
            "sim.fee_plan=tiered",
            "--books-dir",
            str(tmp_path),
        ],
    )
    cli.main()
    s = json.loads((sweep_out / "sweep.json").read_text())["settings"]
    assert s["grid"] == ["sim.edge"] and s["fees"]["billed"] == "tiered"
    assert s["fees"]["liquidity"] == "every fill taking"
    assert s["books"] == str(tmp_path)


# --- closing auction (POST /orders/on-close) ---

CLOSE_MIN = 389  # 15:59


def _day_to_close(last=101.0, volume=60000):
    return flat(CLOSE_MIN, 100.0, volume=volume) + flat(1, last, start=CLOSE_MIN, volume=volume)


def test_market_on_close_fills_whole_at_the_last_price_without_the_spread(tmp_path):
    market, broker = make_broker(tmp_path, _day_to_close(volume=300))  # thin: a wide spread
    broker.place(OPEN + 5, type="MKT", **order())
    moc = broker.place(OPEN + 330 * 60, type="MOC", **order(action="SELL"))  # 15:00
    assert moc.status == "PreSubmitted"
    broker.advance(OPEN + CLOSE_MIN * 60 + 58)  # 15:59:58: the auction hasn't run
    assert moc.filled == 0 and moc.working
    broker.advance(OPEN + 390 * 60 + 60)
    last = OPEN + 390 * 60 - 1
    s = market.series("XYZ", last)
    assert moc.status == "Filled" and moc.avg == s.px[s.index(last)]  # the last price, not the bid
    assert s.bid[s.index(last)] < moc.avg  # not the bid a market sell would take
    assert broker.trips[-1].exit_type == "MOC"


def test_limit_on_close_fills_only_if_the_close_reaches_its_limit(tmp_path):
    _market, broker = make_broker(tmp_path, _day_to_close(101.0))
    broker.place(OPEN + 5, type="MKT", **order(quantity=200))
    miss = broker.place(OPEN + 300 * 60, type="LOC", limit=102.0, **order(action="SELL"))
    hit = broker.place(OPEN + 300 * 60, type="LOC", limit=100.5, **order(action="SELL"))
    broker.advance(OPEN + 390 * 60 + 60)
    assert miss.status == "Cancelled" and miss.filled == 0
    assert hit.status == "Filled" and hit.avg >= 100.5


def test_on_close_orders_after_the_cutoff_are_refused(tmp_path):
    _market, broker = make_broker(tmp_path, _day_to_close())
    late = broker.place(OPEN + 381 * 60, type="MOC", **order(action="SELL"))  # 15:51
    assert late.status == "Inactive" and late.id not in broker.live
    broker.advance(OPEN + 390 * 60 + 60)
    assert late.filled == 0
    ok = broker.place(OPEN + 380 * 60, type="MOC", **order())  # 15:50: in time
    assert ok.status == "PreSubmitted"
    early = datetime(2026, 11, 27, 12, 51, tzinfo=NY).timestamp()  # 13:00 close: cutoff 12:50
    assert not SimBroker._before_cutoff(early)
    assert SimBroker._before_cutoff(early - 120)
    assert not SimBroker._before_cutoff(datetime(2026, 11, 14, 10, 0, tzinfo=NY).timestamp())
    assert SimBroker._auction_second(int(datetime(2026, 11, 27, 13, 0, tzinfo=NY).timestamp()) - 1)


def test_a_stop_in_the_mocs_oca_group_cancels_it_when_it_fills_first(tmp_path):
    bars = (
        flat(200, 100.0) + flat(CLOSE_MIN - 200, 95.0, start=200) + flat(1, 96.0, start=CLOSE_MIN)
    )
    _market, broker = make_broker(tmp_path, bars)
    broker.place(OPEN + 5, type="MKT", **order())
    stop = broker.place(
        OPEN + 6, type="STP", stop=98.0, oca_group="g", oca_type=3, **order(action="SELL")
    )
    moc = broker.place(OPEN + 7, type="MOC", oca_group="g", oca_type=3, **order(action="SELL"))
    broker.advance(OPEN + 390 * 60 + 60)
    assert stop.status == "Filled" and moc.status == "Cancelled" and moc.filled == 0
    assert "XYZ" not in broker.positions  # sold once, not twice


def test_an_moc_in_a_blocking_oca_group_is_refused_and_one_without_block_cancels_the_stop(tmp_path):
    """12-14: IB refused every MOC gap sent into its stop's OCA group of type 1, "Rejected by System:
    Invalid OCA handling method", while the simulator filled them. Types 1 / 2 (with block) are
    refused at once; type 3 is taken, and its fill reduces the stop to nothing."""
    _market, broker = make_broker(tmp_path, _day_to_close(101.0))
    broker.place(OPEN + 5, type="MKT", **order())
    for oca_type in (1, 2):
        bad = broker.place(
            OPEN + 6, type="MOC", oca_group="b", oca_type=oca_type, **order(action="SELL")
        )
        assert bad.status == "Inactive" and bad.id not in broker.live
    stop = broker.place(
        OPEN + 6, type="STP", stop=90.0, oca_group="g", oca_type=3, **order(action="SELL")
    )
    moc = broker.place(OPEN + 7, type="MOC", oca_group="g", oca_type=3, **order(action="SELL"))
    assert moc.status == "PreSubmitted"
    broker.advance(OPEN + 390 * 60 + 60)
    assert moc.status == "Filled" and stop.status == "Cancelled" and stop.filled == 0
    assert "XYZ" not in broker.positions  # sold once, not twice


def test_the_on_close_route_through_the_client(tmp_path):
    async def body(client, broker):
        moc = await client.place_on_close("XYZ", "SELL", 5)
        loc = await client.place_on_close("XYZ", "BUY", 5, 99.004, oca_group="g")
        return moc, loc, broker.orders[loc["orderId"]]

    (moc, loc, placed), _logs = simulate(tmp_path, flat(5, 100.0), body, OPEN + 5)
    assert moc["orderType"] == "MARKET_ON_CLOSE" and moc["status"] == "PreSubmitted"
    assert loc["orderType"] == "LIMIT_ON_CLOSE" and loc["limitPrice"] == 99.0
    # joined without a type: 3, as the backend (IB refuses an on-close order in a blocking group)
    assert (placed.type, placed.limit, placed.oca_group, placed.oca_type) == ("LOC", 99.0, "g", 3)


def test_the_auction_fills_at_the_days_official_close_when_a_daily_bar_has_it(tmp_path):
    """The last minute's close missed IB's official close by a median 3.2 bp, p90 29 bp
    (12-01..07): with a daily bar the auction fills at its close."""
    market, broker = make_broker(tmp_path, _day_to_close(101.0))
    market.store.save(
        "XYZ",
        [
            {
                "date": str(DAY),
                "open": 100.0,
                "high": 101.5,
                "low": 99.5,
                "close": 101.37,
                "volume": 1,
            }
        ],
        kind="1day",
    )
    broker.place(OPEN + 5, type="MKT", **order())
    moc = broker.place(OPEN + 330 * 60, type="MOC", **order(action="SELL"))
    broker.advance(OPEN + 390 * 60 + 60)
    assert moc.status == "Filled" and moc.avg == 101.37
    assert market.auction_price("XYZ", OPEN + 60 * 60 * 24 * 3) is None  # no bar that day
