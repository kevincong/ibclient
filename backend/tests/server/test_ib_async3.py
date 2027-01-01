"""ib_async 3: what changed under the backend, and how the backend reads it the way 2 did."""

from datetime import UTC, date, datetime
from decimal import Decimal

from ib_async import LimitOrder, MarketOrder, Order

from app.core.ib.ib_numbers import bar_time, has, num, qty
from app.core.market_calendar import NY
from app.core.orders.order_tags import ORDER_REF, tagged


def test_every_order_goes_out_with_a_time_in_force():
    """TWS refuses an empty tif from ib_async 3 (error 10052): a close sent as a plain market
    order was cancelled at once in the paper e2e."""
    assert MarketOrder("SELL", 1).tif == ""  # ib_async's default, sent as is
    token = ORDER_REF.set("algo:x")
    try:
        market = tagged(MarketOrder("SELL", 1))
        gtc = tagged(LimitOrder("BUY", 1, 10.0, tif="GTC"))
        bare = tagged(Order(orderType="STP", action="SELL", totalQuantity=1, auxPrice=9.0))
    finally:
        ORDER_REF.reset(token)
    assert market.tif == "DAY" and bare.tif == "DAY"
    assert gtc.tif == "GTC"  # an explicit one is kept
    assert market.orderRef == "algo:x"


def test_numbers_read_as_floats_and_unset_as_none():
    assert num(Decimal("12.5")) == 12.5 and isinstance(num(Decimal("1")), float)
    assert num(None) is None and num(float("nan")) is None and num(1.7976931348623157e308) is None
    assert num(True) is None and num("x") is None
    assert qty(None) == 0.0 and qty(Decimal("-3")) == -3.0
    assert has(1.0) and has(Decimal("0")) and not has(None) and not has(float("nan"))


def test_bar_times_read_in_new_york():
    """ib_async 3 stamps bars in UTC; the bar files and the algos read New York time."""
    utc = datetime(2026, 12, 2, 14, 30, tzinfo=UTC)
    assert bar_time(utc) == datetime(2026, 12, 2, 9, 30, tzinfo=NY)
    assert str(bar_time(utc)) == "2026-12-02 09:30:00-05:00"
    assert bar_time(date(2026, 12, 2)) == date(2026, 12, 2)  # a daily bar's date stays
