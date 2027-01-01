"""POST /positions/close-all (the kill switch) over the real app and service, on a fake broker:
``success`` is true only when nothing was left open. No IBKR."""

import pytest
from ib_async import Stock

from conftest import api_request
from tests.orders.test_close_safety import AAPL, _order, _unreadable, broker  # noqa: F401 (fixture)
from tests.orders.test_services import FakeTrade, _pos

MSFT = Stock("MSFT", "", "USD", conId=9)
NVDA = Stock("NVDA", "", "USD", conId=11)


def close_all():
    r = api_request("POST", "/positions/close-all")
    body = r.json()
    return r.status_code, body, [(row["symbol"], row["status"]) for row in body["data"]]


def test_everything_closed_is_a_success(broker):  # noqa: F811
    ib = broker([_pos(AAPL, 10), _pos(MSFT, -5)])
    status, body, rows = close_all()
    assert (status, body["success"]) == (200, True) and "detail" not in body
    assert rows == [("AAPL", "Submitted"), ("MSFT", "Submitted")]
    sent = [(c.conId, o.action, o.totalQuantity) for c, o in ib.placed]
    assert sent == [(1, "SELL", 10), (9, "BUY", 5)]


def test_nothing_held_is_a_success(broker):  # noqa: F811
    ib = broker([])
    assert close_all() == (200, {"success": True, "data": []}, [])
    assert ib.placed == []


def test_a_failed_close_is_named_and_the_rest_still_close(broker):  # noqa: F811
    ib = broker([_pos(AAPL, 0.5), _pos(MSFT, 5)])  # IB takes no fractional API orders
    status, body, rows = close_all()
    assert (status, body["success"]) == (200, False)
    assert body["detail"] == "Failed to close: AAPL (Error)"
    assert rows == [("AAPL", "Error"), ("MSFT", "Submitted")]
    assert [c.conId for c, _ in ib.placed] == [9]


def test_a_refused_close_is_named(broker):  # noqa: F811
    ib = broker([_pos(AAPL, 10), _pos(MSFT, 5)])
    ib.resting = [FakeTrade(AAPL, _order(7, 0))]  # another client's stop, TWS's list unreadable
    _unreadable(ib)
    _, body, rows = close_all()
    assert body["success"] is False and body["detail"] == "Failed to close: AAPL (Refused)"
    assert rows == [("AAPL", "Refused"), ("MSFT", "Submitted")]


@pytest.mark.parametrize("passes", [1, 2])
def test_a_position_opened_too_late_to_close_is_not_a_success(broker, monkeypatch, passes):  # noqa: F811
    """It answered success true: only Error and Refused rows counted as left open."""
    monkeypatch.setattr("app.services.orders.position_service.CLOSE_ALL_PASSES", passes)
    positions = [_pos(AAPL, 10)]
    ib = broker(positions)
    late = iter([_pos(MSFT, 4), _pos(NVDA, 3)])
    place = ib.placeOrder

    def place_and_enter(contract, order):  # an algo enters again after every close
        trade = place(contract, order)
        positions.append(next(late))
        return trade

    ib.placeOrder = place_and_enter
    _, body, rows = close_all()
    left = ["MSFT", "NVDA"][passes - 1]
    assert rows[-1] == (left, "Residual") and len(rows) == passes + 1
    assert body["success"] is False and body["detail"] == f"Failed to close: {left} (Residual)"
