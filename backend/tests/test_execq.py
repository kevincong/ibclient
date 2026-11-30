"""backtest execq: fills vs the arrival mid, on hand-made known-answer orders."""

import json

import pytest
from backtest import execq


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
