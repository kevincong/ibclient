"""backtest fees: IB's charged commissions vs the fee model, per order."""

import json

import pytest
from backtest import fees


def _fill(
    perm,
    sym,
    sh,
    px,
    side,
    liq,
    venue,
    ref="algo:top_trade_rate",
    exec_id=None,
    time="2026-11-30T15:00:00+00:00",
):
    """A tiered fill charged with a known venue fee per share (its own order)."""
    base = max(0.35, 0.0035 * sh)
    sec = 20.6e-6 * sh * px if side == "SLD" else 0.0
    return {
        "permId": perm,
        "execId": exec_id or f"e{perm}",
        "symbol": sym,
        "shares": sh,
        "price": px,
        "side": side,
        "liquidity": liq,
        "orderRef": ref,
        "time": time,
        "commission": round(base + 0.0002 * sh + venue * sh + sec, 6),
    }


def test_fees_backs_out_the_venue_fees_ib_applied(tmp_path):
    fills = [
        _fill(1, "AAA", 200, 40.0, "BOT", "remove", 0.0030),
        _fill(2, "AAA", 200, 40.2, "SLD", "add", -0.0020),  # a richer rebate than the model's
        _fill(3, "BBB", 300, 2.10, "BOT", "remove", 0.0030, time="2026-11-30T12:15:00+00:00"),
        _fill(4, "CCC", 100, 50.0, "BOT", "remove", 0.0030, ref="probe:tiered", exec_id="p1"),
        {"permId": 9, "secType": "OPT", "shares": 1, "commission": 0.7},
    ]
    text = fees.report(fills, "tiered", {"p1": "fee probe"})
    first = text.splitlines()[0]
    assert first.startswith("fees vs the tiered model: 3 orders")
    assert "venue fee per share, remove: median +0.00300 on 3 orders" in text
    assert "venue fee per share, add: median -0.00200 on 1 orders (model -0.0015)" in text
    assert "liquidity add: 1 orders" in text and "price < $2.50: 1 orders" in text
    # 15:00 UTC = 10:00 NY (RTH); 12:15 UTC = 07:15 NY (pre-market EXT)
    assert "session RTH: 2 orders" in text and "session EXT: 1 orders" in text
    assert "excluded (e2e / probe) orders: 1 orders" in text and "probe:tiered" in text
    # the rebate is 0.0005/share richer than modelled: the add order is charged $0.10 less
    add = next(r for r in fees.order_rows(fills, "tiered") if r["liquidity"] == "add")
    assert add["error"] == pytest.approx(-0.0005 * 200, abs=1e-4)
    # from a saved day through main()
    (tmp_path / "2026-11-30.json").write_text(json.dumps(fills))
    (tmp_path / "excluded.json").write_text(json.dumps([{"execId": "p1", "reason": "probe"}]))
    out = fees.main(None, "tiered", str(tmp_path))
    assert out.startswith("2026-11-30\nfees vs the tiered model: 3 orders")


def test_fees_on_fixed_matches_to_the_cent_and_skips_venue_estimates():
    fills = [
        {
            "permId": 1,
            "symbol": "AAA",
            "shares": 30,
            "price": 50.0,
            "side": "BOT",
            "commission": 1.0,
        },
        {
            "permId": 2,
            "symbol": "AAA",
            "shares": 30,
            "price": 50.0,
            "side": "SLD",
            "commission": round(1.0 + 20.6e-6 * 1500, 4),
        },
    ]
    text = fees.report(fills, "fixed")
    assert "2 orders: charged $2.03, modelled $2.03 (+0%)" in text and "2 within 1 cent" in text
    assert "venue fee" not in text
    assert fees.report([], "fixed") == "fees (fixed): no stock orders with commissions"


def test_fees_refuses_a_day_that_was_not_saved(tmp_path):
    with pytest.raises(SystemExit, match="no saved executions for 2026-11-30"):
        fees.main("2026-11-30", "tiered", str(tmp_path))
