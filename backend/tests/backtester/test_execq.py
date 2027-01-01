"""backtest execq: fills vs the arrival mid, on hand-made known-answer orders."""

import json
from datetime import datetime

import pytest
from backtest.performance import execq


def _fill(eid, order, side, shares, price, bid=None, ask=None, age=0.2, ref="algo:x", liq="remove"):
    return {
        "execId": eid,
        "orderId": order,
        "permId": order,
        "time": "2026-11-30T15:00:00+00:00",  # 10:00 New York: RTH
        "symbol": "ABC",
        "secType": "STK",
        "side": side,
        "shares": shares,
        "price": price,
        "orderRef": ref,
        "liquidity": liq,
        "arrivalBid": bid,
        "arrivalAsk": ask,
        "arrivalAgeS": age if bid is not None else None,
    }


def _by_order(fills):
    return {r["order"]: r for r in execq.order_rows(fills)}


def test_costs_are_signed_against_the_arrival_mid():
    rows = _by_order(
        [
            _fill("a", 1, "BOT", 100, 10.01, 10.00, 10.02),  # at the mid
            _fill("b", 2, "BOT", 100, 10.02, 10.00, 10.02),  # at the far touch
            _fill("c", 3, "SLD", 30, 9.99, 10.00, 10.02),  # sold a cent under the bid
            _fill("d", 3, "SLD", 20, 9.99, 10.00, 10.02),  # same order, second fill
            _fill("e", 4, "BOT", 10, 10.00, 10.00, 10.02, liq="add"),  # passive: at the bid
        ]
    )
    assert rows[1]["cost_bp"] == pytest.approx(0) and rows[1]["cost_hs"] == pytest.approx(0)
    assert rows[2]["cost_hs"] == pytest.approx(1.0)
    assert rows[2]["cost_bp"] == pytest.approx(0.01 / 10.01 * 1e4)
    assert rows[3]["shares"] == 50 and rows[3]["cost_hs"] == pytest.approx(2.0)
    assert rows[3]["cost_usd"] == pytest.approx(1.0)
    assert rows[4]["cost_hs"] == pytest.approx(-1.0) and rows[4]["cost_usd"] == pytest.approx(-0.1)


def test_orders_without_a_usable_fresh_arrival_are_counted_not_measured():
    rows = _by_order(
        [
            _fill("a", 1, "BOT", 10, 10.0),  # no arrival (a stop, a child, no line)
            _fill("b", 2, "BOT", 10, 10.0, 10.00, 10.02, age=9.0),  # stale
            _fill("c", 3, "BOT", 10, 10.0, 10.02, 10.00),  # crossed quote
            _fill("d", 4, "BOT", 10, 10.0, 10.00, 10.02),
            _fill("e", 4, "SLD", 10, 10.0, 10.00, 10.02),  # both sides on one order id
        ]
    )
    assert [rows[k]["status"] for k in (1, 2, 3, 4)] == [
        "no arrival",
        "stale",
        "unusable",
        "unusable",
    ]
    assert all(rows[k]["cost_usd"] is None for k in rows)


def test_report_groups_and_puts_excluded_fills_apart(tmp_path):
    fills = [
        _fill("a", 1, "BOT", 100, 10.02, 10.00, 10.02, ref="algo:ttr"),
        _fill("b", 2, "BOT", 100, 10.01, 10.00, 10.02, ref="algo:orb", liq="add"),
        _fill("c", 3, "BOT", 100, 10.0),
        _fill("p", 9, "BOT", 1, 10.02, 10.00, 10.02, ref="probe:tiered"),
    ]
    (tmp_path / "2026-11-30.json").write_text(json.dumps(fills))
    (tmp_path / "excluded.json").write_text(json.dumps([{"execId": "p", "reason": "probe"}]))
    text = execq.main(["2026-11-30"], str(tmp_path))
    assert "2 of 3 measured" in text and "1 without an arrival" in text
    assert "owner algo:ttr: 1 of 1 measured: median +10.0 bp, +1.00 half-spreads; $+1.00" in text
    assert "liquidity add: 1 of 1 measured: median +0.0 bp, +0.00 half-spreads" in text
    assert "session RTH: 2 of 3 measured" in text
    assert "excluded (e2e / probe) orders: 1 of 1 measured" in text
    assert text.index("excluded") > text.index("costliest")


def test_a_day_with_no_arrivals_says_so():
    text = execq.report([_fill("a", 1, "BOT", 10, 10.0)])
    assert "1 orders, none measured" in text and "1 without an arrival" in text


def test_arrivals_are_grouped_by_source():
    fills = [
        _fill("a", 1, "BOT", 100, 10.02, 10.00, 10.02),  # no source field: a quote arrival
        _fill("b", 2, "BOT", 100, 10.02, 10.00, 10.04) | {"arrivalSource": "depth"},
    ]
    text = execq.report(fills)
    assert "arrival source quote: 1 of 1 measured" in text
    assert "arrival source depth: 1 of 1 measured" in text


def _bars(store, symbol, daily, minutes):
    """daily: {date: (low, close)}; minutes: [(HH:MM New York on 2026-11-30, low)]."""
    store.save(
        symbol,
        [
            {"date": d, "open": c, "high": c, "low": lo, "close": c, "volume": 1}
            for d, (lo, c) in daily.items()
        ],
        kind="1day",
    )
    store.save(
        symbol,
        [
            {
                "date": f"2026-11-30 {hm}:00",
                "open": lo,
                "high": lo,
                "low": lo,
                "close": lo,
                "volume": 1,
            }
            for hm, lo in minutes
        ],
    )


def _ssr_book(tmp_path):
    from backtest.bars import DataStore

    store = DataStore(str(tmp_path))
    calm = {"2026-11-25": (99.0, 100.0), "2026-11-27": (98.0, 100.0)}  # 11-26 is Thanksgiving
    _bars(store, "DROP", calm, [("09:30", 95.0), ("09:31", 89.9), ("09:32", 92.0)])
    _bars(
        store, "CARRY", {"2026-11-25": (99.0, 100.0), "2026-11-27": (89.0, 91.0)}, [("09:30", 92.0)]
    )
    _bars(store, "CALM", calm, [("09:30", 99.0), ("09:31", 99.5)])
    _bars(store, "GAP", {"2026-11-27": (98.0, 100.0)}, [("09:30", 99.0)])  # 11-25 missing
    return execq.SsrBook([str(tmp_path)])


def test_ssr_from_a_regular_session_drop_carry_over_and_missing_bars(tmp_path):
    book = _ssr_book(tmp_path)

    def at(hms):
        return datetime.fromisoformat(f"2026-11-30T{hms}-05:00").timestamp()

    assert book.restricted("DROP", at("09:31:30")) is False  # 09:31 (low 89.9) not finished yet
    assert book.restricted("DROP", at("09:32:30")) is True
    assert book.restricted("CARRY", at("09:30:10")) is True  # yesterday's 89 <= 0.9 x 100
    assert book.restricted("CARRY", at("07:00:00")) is True  # all day, pre-market included
    assert book.restricted("CALM", at("09:31:30")) is False
    assert book.restricted("DROP", at("07:00:00")) is False  # no trigger before the open
    assert book.restricted("DROP", at("09:30:20")) is None  # no finished minute yet
    assert book.restricted("GAP", at("09:31:00")) is None  # 11-25 missing
    assert book.restricted("NONE", at("09:31:00")) is None


def test_short_sales_follow_the_account_position_and_get_their_ssr_line(tmp_path):
    def fill(eid, order, side, shares, hm, symbol="DROP"):
        f = _fill(eid, order, side, shares, 90.0, 90.0, 90.02)
        f.update(symbol=symbol, time=f"2026-11-30T{hm}:00-05:00")
        return f

    prior = [fill("p", 9, "BOT", 10, "10:00", symbol="CALM")]  # long CALM from an earlier day
    fills = [
        fill("a", 1, "BOT", 50, "09:33"),
        fill("b", 2, "SLD", 50, "09:40"),  # sells the long: not a short sale
        fill("c", 3, "SLD", 20, "09:45"),  # flat -> short
        fill("d", 4, "SLD", 10, "09:50", symbol="CALM"),  # sells the earlier long
        fill("e", 5, "SLD", 5, "09:55", symbol="CALM"),  # now flat -> short
    ]
    rows = execq.order_rows(fills)
    execq.mark_short_sales(rows, prior)
    short = {r["order"]: r["short"] for r in rows}
    assert short == {1: False, 2: False, 3: True, 4: False, 5: True}
    text = execq.report(fills, {}, prior, _ssr_book(tmp_path))
    assert "short sales, SSR restricted: 1 of 1 measured" in text
    assert "short sales, SSR not restricted: 1 of 1 measured" in text


def test_coverage_by_owner_and_leg_shows_an_unmeasured_leg():
    """A close (IB booked realized P&L on a fill: 0 / null on opens, the 11-24..12-01 and the
    ib_async 3 days' forms) without an arrival shows as its own leg: on 11-30..12-03 gap
    continuation's 15:55 closes were 1 of 17 measured and the overall line hid it."""
    opened = [
        _fill("o1", 1, "BOT", 10, 10.02, 10.00, 10.02),
        _fill("o2", 2, "BOT", 10, 10.02, 10.00, 10.02),
    ]
    opened[0]["realizedPNL"] = 0.0  # older saves: 0 on an opening fill
    opened[1]["realizedPNL"] = None  # ib_async 3 saves: unset
    closes = [_fill("c1", 3, "SLD", 10, 10.10), _fill("c2", 4, "SLD", 10, 10.10)]  # no arrival
    for f in closes:
        f["realizedPNL"] = 0.75
    rows = _by_order(opened + closes)
    assert [rows[k]["leg"] for k in (1, 2, 3, 4)] == ["open", "open", "close", "close"]
    text = execq.report(opened + closes)
    assert "owner, leg algo:x open: 2 of 2 measured" in text
    assert "owner, leg algo:x close: 2 orders, none measured" in text


def test_the_simulator_serves_the_same_ssr_state_at_sim_time(tmp_path, monkeypatch):
    """``/market/ssr`` in a backtest: SsrBook on the simulation's own bars, no look-ahead."""
    import asyncio

    from backtest.bars import DataStore
    from backtest.sim.broker import SimBroker
    from backtest.sim.server import SimBackend
    from backtest.sim.synth import MarketSim, SimParams

    from app.core import clock

    _ssr_book(tmp_path)  # writes the bars
    params = SimParams()
    market = MarketSim(DataStore(str(tmp_path)), params)
    http = SimBackend(market, SimBroker(market, params)).client()

    def ssr(symbol, hms):
        now = datetime.fromisoformat(f"2026-11-30T{hms}-05:00").timestamp()
        monkeypatch.setattr(clock, "time", lambda: now)
        r = asyncio.run(http.get(f"/market/ssr/{symbol}"))
        assert r.status_code == 200 and r.json()["success"]
        return r.json()["data"]

    assert ssr("DROP", "09:31:30")["restricted"] is False  # the 89.9 minute isn't finished
    assert ssr("DROP", "09:32:30") == {
        "symbol": "DROP",
        "day": "2026-11-30",
        "restricted": True,
        "carried_over": None,
        "triggered_today": None,
        "prev_close": None,
        "trigger_price": None,
        "today_low": None,
    }
    assert ssr("CARRY", "07:00:00")["restricted"] is True
    assert ssr("GAP", "09:31:00")["restricted"] is None


def _stop_fill(
    eid, order, side, shares, price, kind, stop, bid=None, ask=None, age=0.2, ref="algo:ttr"
):
    f = _fill(eid, order, side, shares, price, ref=ref)
    f |= {"stopOrderType": kind, "stopPrice": stop, "stopBid": bid, "stopAsk": ask}
    f["stopQuoteAgeS"] = age if bid is not None else None
    return f


def test_stop_fills_are_measured_against_their_level_and_the_quote_at_the_stop():
    rows = _by_order(
        [
            # a long's sell stop at 10.00 filled 2 c under it: 20 bp past, $2 on 100 sh
            _stop_fill("a", 1, "SLD", 100, 9.98, "STP", 10.00, 9.98, 10.00),
            # a short's buy stop at 20.00 filled at 20.01, in two fills
            _stop_fill("b", 2, "BOT", 30, 20.01, "FIX PEGGED", 20.00, 20.00, 20.02),
            _stop_fill("c", 2, "BOT", 20, 20.01, "FIX PEGGED", 20.00),
            # a trail whose reported level lagged: filled above the sell stop (better)
            _stop_fill("d", 3, "SLD", 10, 50.10, "TRAIL", 50.00, 49.00, 49.02),  # quote 2% off
            _stop_fill(
                "e", 4, "SLD", 10, 30.00, "STP", 30.00, 29.99, 30.01, age=9.0
            ),  # stale quote
            _fill("f", 5, "SLD", 10, 30.00),  # not a stop
        ]
    )
    a, b, d, e, f = rows[1], rows[2], rows[3], rows[4], rows[5]
    assert a["stop_bp"] == pytest.approx(20.0) and a["stop_usd"] == pytest.approx(2.0)
    assert a["stop_quote"] == "used" and a["stop_hs"] == pytest.approx(1.0)  # sold at the bid
    assert (
        b["shares"] == 50
        and b["stop_bp"] == pytest.approx(5.0)
        and b["stop_usd"] == pytest.approx(0.5)
    )
    assert b["stop_hs"] == pytest.approx(0.0)  # bought at the mid 20.01
    assert (
        d["stop_bp"] == pytest.approx(-20.0) and d["stop_quote"] == "off" and d["stop_hs"] is None
    )
    assert e["stop_bp"] == pytest.approx(0.0) and e["stop_quote"] == "stale"
    assert f["stop_type"] is None and f["stop_bp"] is None
    text = execq.report(
        [
            _stop_fill("a", 1, "SLD", 100, 9.98, "STP", 10.00, 9.98, 10.00),
            _stop_fill("d", 3, "SLD", 10, 50.10, "TRAIL", 50.00, 49.00, 49.02),
            _stop_fill("e", 4, "SLD", 10, 30.00, "STP", 30.00, 29.99, 30.01, age=9.0),
        ]
    )
    assert "stop fills vs their stop level: 3 of 3 with a level: median +0.0 bp" in text
    assert "past the stop, $+1.00; 1 past it, 1 at it, 1 better" in text  # +$2, -$1, $0
    assert "vs the quote at the stop: 1 measured, median +1.00 half-spreads" in text
    assert "(2 quote(s) stale or off the fill)" in text
    assert "  type TRAIL: 1 of 1 with a level: median -20.0 bp" in text
