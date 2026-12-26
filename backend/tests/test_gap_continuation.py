"""Gap continuation algo: the gap / ATR read, the day's entry pass (short the
gap-downs, with GAP_LONGS also long the gap-ups, ranked by gap size), the disaster
stop, the end-of-day flatten, restart adoption, and a simulated day end to end."""

import asyncio
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gap_continuation_algo as gap
from backtest import fetch, runner
from backtest.data import DataStore

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 7, 2, 10, 0, 5, tzinfo=NY)  # Thursday, just after 10:00


def daily(prev_close: float, today_open: float, day: str = "2026-07-02") -> list[dict]:
    """Five quiet sessions with a $2 range, then today's bar."""
    bars = [
        {
            "date": f"2026-06-{24 + i}",
            "open": prev_close,
            "high": prev_close + 1,
            "low": prev_close - 1,
            "close": prev_close,
            "volume": 1e6,
        }
        for i in range(5)
    ]
    today = {"date": day, "open": today_open, "volume": 1e5}
    return [*bars, today | {"high": today_open + 0.5, "low": today_open - 0.5, "close": today_open}]


def quote(symbol: str, mid: float, spread_pct: float = 0.0004) -> dict:
    half = mid * spread_pct / 2
    return {
        "symbol": symbol,
        "bid": round(mid - half, 2),
        "ask": round(mid + half, 2),
        "last": mid,
        "spread_pct": spread_pct,
    }


def test_gap_and_atr():
    assert gap.gap_and_atr(daily(100.0, 103.0), "20260702") == (103.0 / 100.0 - 1, 2.0)
    assert gap.gap_and_atr(daily(100.0, 103.0), "20260703") is None  # no bar for today yet
    assert gap.gap_and_atr(daily(100.0, 103.0)[-3:], "20260702") is None  # too little history


def make_algo(broker, monkeypatch, symbols, now=NOW, longs=True, stop_atr=1.0):
    """With longs and a 1-ATR stop, its rules until 2026-12: both sides are still in the code."""
    monkeypatch.setattr(gap, "ALLOW_LONG", longs)
    monkeypatch.setattr(gap, "STOP_ATR_MULT", stop_atr)
    monkeypatch.setattr(gap, "now_ny", lambda: now)
    monkeypatch.setattr(gap, "SYMBOLS", symbols)
    algo = gap.GapContinuationAlgo()
    algo.backend.http = broker.client()
    return algo


def test_enters_the_biggest_gaps_in_their_direction_and_flattens(broker, monkeypatch):
    monkeypatch.setattr(gap, "TOP_N", 2)
    monkeypatch.setattr(gap, "MAX_ATTEMPTS", 4)
    gaps = {"UP": 104.0, "DOWN": 95.0, "WIDE": 108.0, "SMALL": 102.0, "FLAT": 100.2}
    for symbol, opened in gaps.items():
        broker.history[symbol] = daily(100.0, opened)
        broker.quotes[symbol] = quote(symbol, opened)
    broker.quotes["WIDE"] = quote("WIDE", 108.0, spread_pct=0.01)  # biggest gap, untradable
    algo = make_algo(broker, monkeypatch, list(gaps))

    async def run():
        await algo._cycle()
        # WIDE is skipped for its spread; the next two by |gap| are DOWN and UP.
        assert set(algo.active) == {"DOWN", "UP"}
        up, down = algo.active["UP"], algo.active["DOWN"]
        assert (up.side, down.side) == (1, -1)
        assert up.shares == int(gap.NOTIONAL // up.entry_price)
        assert up.stop_price == round(up.entry_price - 2.0, 2)  # 1 ATR ($2) below
        assert down.stop_price == round(down.entry_price + 2.0, 2)  # 1 ATR above the short
        assert broker.positions["DOWN"]["position"] == -down.shares
        assert {o["symbol"]: o["action"] for o in broker.orders_of("stop")} == {
            "UP": "SELL",
            "DOWN": "BUY",
        }

        # One entry pass a day: nothing more is opened on later cycles.
        await algo._cycle()
        assert len(broker.orders_of("limit")) == 2

        # The short's stop fires at the broker: booked at the stop price.
        down.entry_time = NOW - timedelta(minutes=5)
        broker.positions.pop("DOWN")
        await algo._cycle()
        assert "DOWN" not in algo.active
        assert abs(algo.daily_pnl - (-2.0 * down.shares)) < 0.01

        # 15:55: the stop is cancelled, then the position closed.
        monkeypatch.setattr(gap, "now_ny", lambda: NOW.replace(hour=15, minute=56))
        broker.requests.clear()
        await algo._cycle()
        assert not algo.active and "UP" not in broker.positions
        assert up.stop_id is None and broker.cancelled
        # The close goes out right after a quote read, so the backend has a streaming line
        # to stamp its arrival quote from (execq measures the exit's crossing cost).
        paths = [r.url.path for r in broker.requests]
        assert "/market/quote/UP" in paths[: paths.index("/positions/close/UP")]
        await algo.backend.aclose()

    asyncio.run(run())


def test_as_shipped_it_only_sells_the_biggest_gap_downs_short(broker, monkeypatch):
    """No longs since 2026-12, however big the gap-up, and the stop three daily ranges away."""
    assert (gap.ALLOW_LONG, gap.ALLOW_SHORT, gap.STOP_ATR_MULT) == (False, True, 3.0)
    monkeypatch.setattr(gap, "TOP_N", 2)
    for symbol, opened in {"UP": 112.0, "D3": 97.0, "D8": 92.0, "D5": 95.0, "D05": 99.5}.items():
        broker.history[symbol] = daily(100.0, opened)
        broker.quotes[symbol] = quote(symbol, opened)
    algo = make_algo(
        broker,
        monkeypatch,
        ["UP", "D3", "D8", "D5", "D05"],
        longs=gap.ALLOW_LONG,
        stop_atr=gap.STOP_ATR_MULT,
    )

    async def run():
        await algo._cycle()
        assert list(algo.active) == ["D8", "D5"]
        for pos in algo.active.values():
            assert pos.side == -1 and pos.stop_price == round(pos.entry_price + 6.0, 2)  # 3 x $2
        assert {o["action"] for o in broker.orders_of("limit")} == {"SELL"}
        await algo.backend.aclose()

    asyncio.run(run())


def test_close_goes_out_when_the_quote_read_fails(broker, monkeypatch):
    """The quote before the end-of-day close only measures: a failed read never holds it up."""
    broker.history["UP"] = daily(100.0, 104.0)
    broker.quotes["UP"] = quote("UP", 104.0)
    algo = make_algo(broker, monkeypatch, ["UP"])

    async def run():
        await algo._cycle()
        assert set(algo.active) == {"UP"}
        broker.quotes.pop("UP")  # the quote now answers 500
        monkeypatch.setattr(gap, "now_ny", lambda: NOW.replace(hour=15, minute=56))
        broker.requests.clear()
        await algo._cycle()
        assert not algo.active and "UP" not in broker.positions
        assert "/market/quote/UP" in [r.url.path for r in broker.requests]
        await algo.backend.aclose()

    asyncio.run(run())


def test_no_entries_on_stale_data_or_after_the_window(broker, monkeypatch):
    broker.history["UP"] = daily(100.0, 104.0)
    broker.quotes["UP"] = quote("UP", 104.0)

    async def run():
        broker.data_live = False
        algo = make_algo(broker, monkeypatch, ["UP"])
        await algo._cycle()
        assert not algo.active and not algo.entered_today  # waits for live data
        broker.data_live = True

        late = make_algo(broker, monkeypatch, ["UP"], now=NOW.replace(hour=11))
        await late._cycle()
        assert not late.active and not broker.orders
        await algo.backend.aclose()
        await late.backend.aclose()

    asyncio.run(run())


def test_restart_keeps_the_working_stop(broker, monkeypatch):
    algo = make_algo(broker, monkeypatch, ["UP"])
    algo.backend.ledger.add("UP", 14)
    broker.positions["UP"] = {"symbol": "UP", "position": 14, "avgCost": 104.0, "marketPrice": 105}
    broker.positions["HAND"] = {"symbol": "HAND", "position": 5, "avgCost": 50.0}
    broker.open_orders = [
        {
            "orderId": 7,
            "symbol": "UP",
            "action": "SELL",
            "orderType": "STP",
            "auxPrice": 102.0,
            "orderRef": "algo:gap_continuation",
        }
    ]

    async def run():
        await algo._reconcile()
        assert set(algo.active) == {"UP"}  # the manual position is not adopted
        assert algo.active["UP"].stop_id == 7 and algo.active["UP"].stop_price == 102.0
        assert not broker.orders_of("stop")  # no second stop
        assert algo.entered_today
        await algo.backend.aclose()

    asyncio.run(run())


def moc_day(broker, monkeypatch, symbols=("UP",)):
    """GAP_EXIT_MOC on: the 10:00 entries, then a clock the test moves (``at(h, m, s)``)."""
    monkeypatch.setattr(gap, "EXIT_MOC", True)
    for symbol in symbols:
        broker.history[symbol] = daily(100.0, 104.0)
        broker.quotes[symbol] = quote(symbol, 104.0)
    algo = make_algo(broker, monkeypatch, list(symbols))
    clock = [NOW]
    monkeypatch.setattr(gap, "now_ny", lambda: clock[0])

    def at(h, m, s=0):
        clock[0] = NOW.replace(hour=h, minute=m, second=s)

    return algo, at


def test_moc_exit_joins_the_stops_oca_group_and_leaves_the_close_to_the_auction(
    broker, monkeypatch
):
    algo, at = moc_day(broker, monkeypatch)

    async def run():
        await algo._cycle()
        pos = algo.active["UP"]
        # the stop gets an OCA group of type 3: IB rejects an MOC in a blocking group (1 / 2),
        # "Invalid OCA handling method" (12-14: all 5 MOCs), and a group's orders share one type
        assert broker.orders_of("limit")[0]["oca_type"] == 3
        assert pos.oca_group == f"TWS{broker.orders_of('limit')[0]['orderId']}"  # TWS's name
        at(15, 44, 59)
        await algo._cycle()
        assert not broker.orders_of("on-close")  # not before MOC_AT
        at(15, 45, 10)
        broker.requests.clear()
        await algo._cycle()
        (moc,) = broker.orders_of("on-close")
        assert (moc["symbol"], moc["action"], moc["quantity"]) == ("UP", "SELL", pos.shares)
        assert moc["oca_group"] == pos.oca_group and pos.moc_id == moc["orderId"]
        assert moc["oca_type"] == 3  # the same type as the stop it joins
        paths = [r.url.path for r in broker.requests]
        assert paths.index("/market/quote/UP") < paths.index("/orders/on-close")  # arrival quote
        await algo._cycle()
        assert len(broker.orders_of("on-close")) == 1  # sent once
        at(15, 56)
        await algo._cycle()
        # 15:55: the MOC still works, so neither the stop is cancelled nor the position closed.
        assert "UP" in algo.active and not broker.cancelled
        assert "/positions/close/UP" not in [r.url.path for r in broker.requests]
        # The auction fills it: booked after the close as a "moc" exit.
        broker.positions.pop("UP")
        at(16, 0, 30)
        await algo._cycle()
        assert not algo.active and pos.moc_id is not None
        await algo.backend.aclose()

    asyncio.run(run())


def test_refused_or_cancelled_mocs_close_at_1555_and_leftovers_after_hours(broker, monkeypatch):
    algo, at = moc_day(broker, monkeypatch, ("UP", "DOWNX", "LEFT"))
    broker.history["DOWNX"] = daily(100.0, 95.0)
    broker.quotes["DOWNX"] = quote("DOWNX", 95.0)

    async def run():
        await algo._cycle()
        assert set(algo.active) == {"UP", "DOWNX", "LEFT"}
        at(15, 45, 10)
        broker.on_close_status["UP"] = "Inactive"  # UP's MOC refused (e.g. past the cutoff)
        await algo._cycle()
        up, down, left = (algo.active[s] for s in ("UP", "DOWNX", "LEFT"))
        assert up.moc_id is None and up.oca_group is None
        await algo._cycle()
        assert len(broker.orders_of("on-close")) == 3 and up.moc_id is None  # no retry for UP
        assert down.moc_id is not None
        assert {o["symbol"]: o["action"] for o in broker.orders_of("on-close")}["DOWNX"] == "BUY"
        broker.status[down.moc_id] = "Cancelled"  # DOWNX's MOC cancelled before 15:55
        at(15, 56)
        await algo._cycle()
        # UP and DOWNX close at 15:55, stops cancelled first; LEFT waits for the auction.
        assert set(algo.active) == {"LEFT"}
        assert "UP" not in broker.positions and "DOWNX" not in broker.positions
        assert up.stop_id is None and down.stop_id is None and left.stop_id not in broker.cancelled
        # The auction leaves LEFT held: after MOC_SETTLE it is closed after hours, MOC cancelled.
        at(16, 1)
        await algo._cycle()
        assert "LEFT" in algo.active
        moc_id = left.moc_id
        at(16, 2, 5)
        await algo._cycle()
        assert "LEFT" not in broker.positions and moc_id in broker.cancelled
        await algo._cycle()  # booked once a read shows it flat
        assert not algo.active
        await algo.backend.aclose()

    asyncio.run(run())


def close_calls(broker, symbol):
    return sum(r.url.path == f"/positions/close/{symbol}" for r in broker.requests)


def test_an_after_hours_close_is_resent_until_a_read_shows_the_position_flat(broker, monkeypatch):
    """The auction leaves LEFT held: its close is refused, then accepted but resting (after hours a
    marketable limit may not fill), and it is resent every cycle until the position is gone; a
    failed positions read books and closes nothing."""
    algo, at = moc_day(broker, monkeypatch, ("LEFT",))

    async def run():
        await algo._cycle()
        at(15, 45, 10)
        await algo._cycle()
        assert algo.active["LEFT"].moc_id is not None
        at(16, 2, 5)
        broker.close_status["LEFT"] = 500
        broker.requests.clear()
        stop_id = algo.active["LEFT"].stop_id
        await algo._cycle()
        assert stop_id in broker.cancelled  # cancel-then-close: never a live stop beside the close
        await algo._cycle()
        assert close_calls(broker, "LEFT") == 2 and "LEFT" in algo.active  # refused: retried
        broker.close_status.clear()
        broker.close_fills = False  # accepted, rests unfilled
        await algo._cycle()
        await algo._cycle()
        assert close_calls(broker, "LEFT") == 4 and "LEFT" in algo.active  # sent is not flat
        broker.positions_fail = True  # an unknown read: nothing booked, nothing sent
        await algo._cycle()
        assert close_calls(broker, "LEFT") == 4 and "LEFT" in algo.active
        broker.positions_fail = False
        # NOW's night and July 3 are a holiday's CLOSED session; the week after is open.
        for when, calls in (
            (datetime(2026, 7, 4, 12, 0, tzinfo=NY), 4),  # Saturday, CLOSED: nothing sent
            (datetime(2026, 7, 6, 23, 30, tzinfo=NY), 5),  # Monday night (overnight): resent
            (datetime(2026, 7, 7, 0, 30, tzinfo=NY), 6),  # past midnight: still resent
        ):
            monkeypatch.setattr(gap, "now_ny", lambda when=when: when)
            await algo._cycle()
            assert close_calls(broker, "LEFT") == calls and "LEFT" in algo.active, when
        broker.positions.pop("LEFT")  # the limit filled
        await algo._cycle()
        assert not algo.active and close_calls(broker, "LEFT") == 6
        await algo.backend.aclose()

    asyncio.run(run())


def test_a_1555_close_that_fails_is_retried_after_the_close(broker, monkeypatch):
    """Shipped exit (no MOC): a 15:55 close still failing at 16:00 kept its stop cancelled and,
    before this, was never sent again."""
    broker.history["UP"] = daily(100.0, 104.0)
    broker.quotes["UP"] = quote("UP", 104.0)
    clock = [NOW]
    algo = make_algo(broker, monkeypatch, ["UP"])
    monkeypatch.setattr(gap, "now_ny", lambda: clock[0])

    async def run():
        await algo._cycle()
        broker.close_status["UP"] = 500
        clock[0] = NOW.replace(hour=15, minute=59, second=50)
        await algo._cycle()
        assert "UP" in algo.active and algo.active["UP"].stop_id is None
        broker.close_status.clear()
        clock[0] = NOW.replace(hour=16, minute=0, second=5)
        broker.requests.clear()
        await algo._cycle()
        assert close_calls(broker, "UP") == 1 and "UP" not in broker.positions
        await algo._cycle()
        assert not algo.active
        await algo.backend.aclose()

    asyncio.run(run())


def test_moc_exit_switched_off_sends_none_and_flatten_owned_cancels_it(broker, monkeypatch):
    monkeypatch.setattr(gap, "EXIT_MOC", False)  # GAP_EXIT_MOC=0
    broker.history["UP"] = daily(100.0, 104.0)
    broker.quotes["UP"] = quote("UP", 104.0)
    algo = make_algo(broker, monkeypatch, ["UP"])

    async def run():
        await algo._cycle()
        assert "oca_type" not in broker.orders_of("limit")[0]
        monkeypatch.setattr(gap, "now_ny", lambda: NOW.replace(hour=15, minute=46))
        await algo._cycle()
        assert not broker.orders_of("on-close")
        # On, a stop/flatten signal closes a position whose MOC works, MOC cancelled first.
        monkeypatch.setattr(gap, "EXIT_MOC", True)
        algo.active["UP"].oca_group = "G"
        await algo._cycle()
        moc_id = algo.active["UP"].moc_id
        await algo.flatten_owned()
        assert not algo.active and moc_id in broker.cancelled
        await algo.backend.aclose()

    asyncio.run(run())


def test_restart_adopts_a_working_moc_and_the_stops_group(broker, monkeypatch):
    monkeypatch.setattr(gap, "EXIT_MOC", True)
    algo = make_algo(broker, monkeypatch, ["UP"])
    algo.backend.ledger.add("UP", 14)
    broker.positions["UP"] = {"symbol": "UP", "position": 14, "avgCost": 104.0, "marketPrice": 105}
    broker.open_orders = [
        {
            "orderId": 7,
            "symbol": "UP",
            "action": "SELL",
            "orderType": "STP",
            "auxPrice": 102.0,
            "ocaGroup": "G7",
            "orderRef": "algo:gap_continuation",
        },
        {
            "orderId": 8,
            "symbol": "UP",
            "action": "SELL",
            "orderType": "MOC",
            "orderRef": "algo:gap_continuation",
        },
    ]

    async def run():
        await algo._reconcile()
        pos = algo.active["UP"]
        assert (pos.stop_id, pos.oca_group, pos.moc_id) == (7, "G7", 8)
        await algo.backend.aclose()

    asyncio.run(run())


def test_ssr_skip_tries_the_next_candidate_and_leaves_longs_alone(broker, monkeypatch):
    """GAP_SKIP_SSR_SHORTS: a restricted gap-down (and one whose state is unknown) is skipped for
    the next candidate; an unrestricted short and every long are entered as before. Off by
    default: the restricted short is entered and /market/ssr is never asked."""
    monkeypatch.setattr(gap, "TOP_N", 3)
    monkeypatch.setattr(gap, "MAX_ATTEMPTS", 6)
    gaps = {"BIGDN": 85.0, "UNK": 88.0, "UP": 108.0, "OKDN": 94.0, "NEXT": 103.0}
    for symbol, opened in gaps.items():
        broker.history[symbol] = daily(100.0, opened)
        broker.quotes[symbol] = quote(symbol, opened)
    broker.ssr = {"BIGDN": True, "OKDN": False}  # UNK: the route answers 404 -> None

    async def run():
        monkeypatch.setattr(gap, "SKIP_SSR_SHORTS", True)
        algo = make_algo(broker, monkeypatch, list(gaps))
        await algo._cycle()
        assert set(algo.active) == {"UP", "OKDN", "NEXT"}  # BIGDN restricted, UNK unknown: skipped
        asked = {
            r.url.path.rsplit("/", 1)[1] for r in broker.requests if "/market/ssr/" in r.url.path
        }
        assert asked == {"BIGDN", "UNK", "OKDN"}  # shorts only
        await algo.backend.aclose()

        broker.orders.clear()
        broker.positions.clear()
        broker.requests.clear()
        os.remove(algo.day_state.path)  # a separate run of the day, not a restart of the first
        monkeypatch.setattr(gap, "SKIP_SSR_SHORTS", False)
        shipped = make_algo(broker, monkeypatch, list(gaps))
        await shipped._cycle()
        assert set(shipped.active) == {"BIGDN", "UNK", "UP"}  # the three largest gaps, as shipped
        assert not any("/market/ssr/" in r.url.path for r in broker.requests)
        await shipped.backend.aclose()

    asyncio.run(run())


def test_runs_in_the_backtester(tmp_path):
    day = date(2026, 11, 13)
    store = DataStore(str(tmp_path / "gen"))
    fetch.generate(store, ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"], 6, day, seed=5, say=str)
    (label, start, end) = runner.windows(
        store, day, day, (datetime.min.time().replace(hour=9, minute=25), _t(16, 5)), False
    )[0]
    result = runner.run_window(
        {
            "algo": "gap_continuation",
            "data_dir": store.root,
            "label": label,
            "start": start,
            "end": end,
            "overrides": {"MIN_GAP_PCT": 0.0, "MIN_PRICE": 0.0},
        }
    )
    assert result["error"] is None and result["open"] == []
    assert result["trades"], "no gap trade was taken"


def _t(hour: int, minute: int):
    return datetime.min.time().replace(hour=hour, minute=minute)


def test_an_exit_is_logged_at_its_fills_by_side(broker, monkeypatch):
    """A stop's fill, not its level, and a short's BOT fill, not the last price seen (the exit line is
    what pnl_check reads); another algo's fill in the symbol never counts, the estimate only without fills."""
    algo = make_algo(broker, monkeypatch, [], now=NOW.replace(hour=13))
    lines = []
    monkeypatch.setattr(gap, "log", lines.append)
    entry = NOW.replace(hour=10, minute=0)

    def at(hour, minute):
        return NOW.replace(hour=hour, minute=minute).astimezone(ZoneInfo("UTC")).isoformat()

    long_ = gap.ActivePosition("MOD", 1, 7, 198.90, 194.0, entry, last_market_price=196.0)
    short = gap.ActivePosition("TSLL", -1, 178, 8.43, 8.80, entry, last_market_price=8.30)
    broker.executions = [
        {"symbol": "MOD", "side": "SLD", "shares": 7.0, "price": 193.62, "orderRef": "algo:gap_continuation", "time": at(12, 1)},
        {"symbol": "TSLL", "side": "BOT", "shares": 178.0, "price": 8.31, "orderRef": "algo:top_trade_rate", "time": at(12, 5)},
        {"symbol": "TSLL", "side": "BOT", "shares": 178.0, "price": 8.35, "orderRef": "algo:gap_continuation", "time": at(12, 6)},
    ]  # fmt: skip

    async def run():
        await algo._handle_exit(long_, "stop")
        assert lines[-1].startswith("[MOD] exited @ 193.62 (fills) realized=-36.96 (stop)")
        await algo._handle_exit(short, "eod-flatten")
        assert lines[-1].startswith("[TSLL] exited @ 8.35 (fills) realized=+14.24 (eod-flatten)")
        broker.executions = []
        await algo._handle_exit(long_, "stop")
        assert lines[-1].startswith("[MOD] exited ~@ 194.00 est. realized=-34.30 (stop)")
        await algo.backend.aclose()

    asyncio.run(run())


def test_a_1555_close_is_logged_at_its_fills_reported_after_the_close(broker, monkeypatch):
    """12-08: the 15:55 close of SAIL was sent at 15:55:14 and filled at 15:55:15, so the exit line,
    written at once, carried the last price seen (26.10) instead of the fill (26.16). The line now
    waits for the fills IB reports a moment after the close."""
    algo = make_algo(broker, monkeypatch, [], now=NOW.replace(hour=15, minute=55))
    lines = []
    monkeypatch.setattr(gap, "log", lines.append)
    entry = NOW.replace(hour=10, minute=0)
    pos = gap.ActivePosition("SAIL", 1, 57, 25.96, 24.0, entry, last_market_price=26.10)
    algo.active["SAIL"] = pos
    broker.positions["SAIL"] = {"symbol": "SAIL", "position": 57, "avgCost": 25.96}
    fill_time = NOW.replace(hour=15, minute=55, second=15).astimezone(ZoneInfo("UTC")).isoformat()
    broker.close_execs["SAIL"] = [
        {"symbol": "SAIL", "side": "SLD", "shares": 57.0, "price": 26.16, "orderRef": "algo:gap_continuation", "time": fill_time}
    ]  # fmt: skip

    async def run():
        await algo._close(pos, "eod-flatten")
        assert lines[-1].startswith("[SAIL] exited @ 26.16 (fills) realized=+11.40 (eod-flatten)")
        await algo.backend.aclose()

    asyncio.run(run())


# --- research options BE / BK (the 2026-11-25 pre-registered variants; off by default) ---


def test_be_off_by_default_adds_no_adjustable_stop(broker, monkeypatch):
    broker.history["UP"], broker.quotes["UP"] = daily(100.0, 104.0), quote("UP", 104.0)
    algo = make_algo(broker, monkeypatch, ["UP"])

    async def run():
        await algo._cycle()
        await algo.backend.aclose()

    asyncio.run(run())
    (stop,) = broker.orders_of("stop")
    assert not any(k.startswith("stop_adjust_") for k in stop)


def test_be_moves_the_stop_to_all_cost_break_even_at_its_trigger(broker, monkeypatch):
    monkeypatch.setattr(gap, "BE_ATR", 0.5)
    broker.history["UP"], broker.quotes["UP"] = daily(100.0, 104.0), quote("UP", 104.0)
    broker.history["DN"], broker.quotes["DN"] = daily(100.0, 95.0), quote("DN", 95.0)
    algo = make_algo(broker, monkeypatch, ["UP", "DN"])

    async def run():
        await algo._cycle()
        await algo.backend.aclose()

    asyncio.run(run())
    stops = {o["symbol"]: o for o in broker.orders_of("stop")}
    for sym, side in (("UP", 1), ("DN", -1)):
        stop, q = stops[sym], broker.quotes[sym]
        limit = (q["ask"] if side > 0 else q["bid"]) * (1 + side * gap.QUOTE_BUFFER_PCT)
        level = stop["stop_adjust_stop_price"]
        assert side * (level - limit) > 0  # past the entry: costs covered, never the raw entry
        assert abs(stop["stop_adjust_trigger_price"] - (limit + side * 0.5 * 2.0)) < 0.02  # ATR $2
        assert "stop_adjust_trailing_amount" not in stop  # BE has no trail


def test_net_open_pnl_marks_at_the_mid_after_all_costs():
    pos = gap.ActivePosition("X", -1, 100, 50.0, 52.0, NOW)
    q = {"bid": 48.98, "ask": 49.02}
    want = 100 * (50.0 - 49.0) - gap.commission(100, 50.0) - gap.commission(100, 49.0) - 0.02 * 100
    assert abs(gap.net_open_pnl(pos, q) - want) < 1e-9
    assert gap.net_open_pnl(pos, {"bid": 49.0}) is None
    assert pos.risk == 200.0


def _basket(broker, monkeypatch):
    monkeypatch.setattr(gap, "BASKET_GIVEBACK", 0.5)
    monkeypatch.setattr(gap, "BASKET_ARM", 0.5)
    monkeypatch.setattr(gap, "TOP_N", 2)
    monkeypatch.setattr(gap, "MAX_ATTEMPTS", 4)
    lines = []
    monkeypatch.setattr(gap, "log", lines.append)
    broker.history["UP"], broker.quotes["UP"] = daily(100.0, 104.0), quote("UP", 104.0)
    broker.history["DN"], broker.quotes["DN"] = daily(100.0, 95.0), quote("DN", 95.0)
    return make_algo(broker, monkeypatch, ["UP", "DN"]), lines


def _move(broker, algo, atrs: float) -> None:
    """Both positions `atrs` ATRs ($2 each) in their favour from entry."""
    for sym, pos in algo.active.items():
        broker.quotes[sym] = quote(sym, pos.entry_price + pos.side * atrs * 2.0)


def test_basket_arms_late_then_closes_everything_after_half_its_peak_is_given_back(
    broker, monkeypatch
):
    algo, lines = _basket(broker, monkeypatch)

    async def run():
        await algo._cycle()
        assert set(algo.active) == {"UP", "DN"}
        _move(broker, algo, 0.3)  # up, but under 0.5 x the summed risk: not armed
        await algo._cycle()
        assert algo.basket_peak is None
        _move(broker, algo, -0.4)  # a loss before arming closes nothing
        await algo._cycle()
        assert set(algo.active) == {"UP", "DN"}
        _move(broker, algo, 0.8)  # armed
        await algo._cycle()
        armed = algo.basket_peak
        assert armed is not None and armed > 0
        _move(broker, algo, 1.2)  # new peak
        await algo._cycle()
        assert algo.basket_peak > armed
        _move(broker, algo, 0.7)  # gave back < half of the peak: still held
        await algo._cycle()
        assert set(algo.active) == {"UP", "DN"}
        _move(broker, algo, 0.5)  # more than half given back: all closed
        await algo._cycle()
        assert not algo.active and not broker.positions
        await algo.backend.aclose()

    asyncio.run(run())
    assert any("basket give-back" in line for line in lines)


def test_basket_decides_nothing_without_a_quote_for_every_position(broker, monkeypatch):
    algo, _ = _basket(broker, monkeypatch)

    async def run():
        await algo._cycle()
        _move(broker, algo, 1.0)
        await algo._cycle()
        assert algo.basket_peak is not None
        broker.quotes.pop("DN")
        _move_one = algo.active["UP"]
        broker.quotes["UP"] = quote("UP", _move_one.entry_price)  # UP alone gave it all back
        await algo._cycle()
        assert set(algo.active) == {"UP", "DN"}  # DN unknown: no decision
        await algo.backend.aclose()

    asyncio.run(run())


def test_runs_in_the_backtester_with_be_and_the_basket(tmp_path):
    day = date(2026, 11, 13)
    store = DataStore(str(tmp_path / "gen"))
    fetch.generate(store, ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"], 6, day, seed=5, say=str)
    (label, start, end) = runner.windows(
        store, day, day, (datetime.min.time().replace(hour=9, minute=25), _t(16, 5)), False
    )[0]
    result = runner.run_window(
        {
            "algo": "gap_continuation",
            "data_dir": store.root,
            "label": label,
            "start": start,
            "end": end,
            "overrides": {
                "MIN_GAP_PCT": 0.0,
                "MIN_PRICE": 0.0,
                "BE_ATR": 0.5,
                "BASKET_GIVEBACK": 0.5,
            },
        }
    )
    assert result["error"] is None and result["open"] == []
    assert result["trades"], "no gap trade was taken"


def test_is_leveraged_reads_ibs_long_name_of_etfs_and_etns_only():
    """The pre-registered classifier (2026-11-25): an ETF / ETN whose long name reads leveraged or
    inverse. Names as IB reported them for the recorded gap lists."""
    lev = [
        ("ETF", "PROSHARES ULTRAPRO QQQ"),
        ("ETF", "PROSHARES ULTRAPRO SHORT QQQ"),
        ("ETF", "GRANITESH 2X LNG NVDA ETF"),
        ("ETF", "DIREX DAI SEMI BE 3X ETF-USD"),
        ("ETF", "PROSHARES SHORT S&P500"),
        ("ETN", "MICROSECTORS FANG+ 3X LEVERAGED ETN"),
    ]
    plain = [
        ("ETF", "ISHARES MSCI BRAZIL ETF"),
        ("ETF", "UNITED STATES OIL FUND LP"),
        ("ETF", "ARK 21SHARES BITCOIN ETF"),
        ("COMMON", "PROSHARES ULTRA HOLDINGS"),  # a company, not a fund: never flagged
        ("COMMON", "URBAN OUTFITTERS INC"),
    ]
    for stock_type, name in lev:
        assert gap.is_leveraged({"stockType": stock_type, "longName": name}), name
    for stock_type, name in plain:
        assert not gap.is_leveraged({"stockType": stock_type, "longName": name}), name
    assert not gap.is_leveraged(None) and not gap.is_leveraged({"stockType": "ETF"})


def test_leveraged_products_are_skipped_for_the_next_gapper(broker, monkeypatch):
    """GAP_SKIP_LEVERAGED (default on, R63 G1): a leveraged / inverse ETF on the gap list is passed
    over and the next gapper takes its place. Off: the shipped
    ranking before it, by gap size alone."""
    monkeypatch.setattr(gap, "TOP_N", 2)
    monkeypatch.setattr(gap, "MAX_ATTEMPTS", 4)
    gaps = {"TQQQ": 120.0, "SQQQ": 80.0, "UP": 108.0, "NEXT": 104.0}
    for symbol, opened in gaps.items():
        broker.history[symbol] = daily(100.0, opened)
        broker.quotes[symbol] = quote(symbol, opened)
    broker.contracts = {
        "TQQQ": {"stockType": "ETF", "longName": "PROSHARES ULTRAPRO QQQ"},
        "SQQQ": {"stockType": "ETF", "longName": "PROSHARES ULTRAPRO SHORT QQQ"},
    }

    async def run():
        assert gap.SKIP_LEVERAGED  # the default
        algo = make_algo(broker, monkeypatch, list(gaps))
        await algo._cycle()
        assert set(algo.active) == {"UP", "NEXT"}
        await algo.backend.aclose()

        broker.orders.clear()
        broker.positions.clear()
        os.remove(algo.day_state.path)  # a separate run of the day, not a restart of the first
        monkeypatch.setattr(gap, "SKIP_LEVERAGED", False)
        shipped = make_algo(broker, monkeypatch, list(gaps))
        await shipped._cycle()
        assert set(shipped.active) == {"TQQQ", "SQQQ"}  # the two largest gaps
        await shipped.backend.aclose()

    asyncio.run(run())
