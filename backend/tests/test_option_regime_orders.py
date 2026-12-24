"""option_regime when its orders don't go as planned: closes filled in part or not at all, a backend restart that
forgets an order, legs closed by hand, quotes that can't be trusted. Its trades live for weeks and nothing at
the broker protects them but this algo. On the real app over the fake IB of test_option_regime.py."""

import option_regime_algo as ora
import pytest
from test_option_regime import _open_trade, desk, run  # noqa: F401 - desk is the fixture

# ruff: noqa: F811 - and the tests below take it as an argument


@pytest.fixture
def said(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(ora, "log", lines.append)
    return lines


@pytest.fixture
def two_units(desk, said, monkeypatch):
    """An open credit spread of at least two units, and the price at which it takes its profit."""
    monkeypatch.setattr(ora, "RISK_PER_TRADE", 1500.0)
    monkeypatch.setattr(ora, "MAX_TOTAL_RISK", 3000.0)
    algo = _open_trade(desk)
    monkeypatch.setattr(ora.OptionRegimeAlgo, "_in_entry_window", lambda self: False)
    (trade,) = algo.book.trades
    assert trade.quantity >= 2
    desk.spot = 118.0
    return algo, trade


def test_a_close_filled_in_part_closes_the_rest_and_books_both(desk, said, two_units):
    algo, trade = two_units
    units, desk.fill = trade.quantity, False
    run(algo._cycle())
    first = desk.all_trades[-1]
    desk.fill_order(first, units=1)
    first.orderStatus.status = "Cancelled"  # what was left of it
    desk.fill = True
    run(algo._cycle())  # sees 1 unit gone, sends the rest
    assert trade.quantity == units - 1 and trade.status == "closing"
    assert desk.all_trades[-1].order.totalQuantity == units - 1
    run(algo._cycle())
    assert algo.book.trades == [] and not any(desk.held.values())
    fees = 2 * ora.FEE_PER_CONTRACT * 2
    paid = [float(t.order.lmtPrice) for t in (first, desk.all_trades[-1])]
    whole = -(trade.entry_net + paid[0]) * 100 - fees
    whole += (-(trade.entry_net + paid[1]) * 100 - fees) * (units - 1)
    assert algo.book.realized == pytest.approx(whole)
    assert any(f"exited 1 of {units} units" in line for line in said)
    assert any(f"trade total {whole:+.2f}" in line for line in said)


def test_an_unfilled_close_is_cancelled_and_sent_again_for_more(desk, monkeypatch, two_units):
    algo, trade = two_units
    desk.fill = False
    run(algo._cycle())
    first = desk.all_trades[-1]
    monkeypatch.setattr(ora, "ORDER_TIMEOUT", 0.0)
    run(algo._cycle())
    assert first.orderStatus.status == "Cancelled"
    monkeypatch.setattr(ora, "ORDER_TIMEOUT", 120.0)
    run(algo._cycle())
    second = desk.all_trades[-1]
    assert second is not first and second.order.lmtPrice > first.order.lmtPrice > 0
    assert trade.status == "closing" and trade.quantity == second.order.totalQuantity


@pytest.mark.parametrize("held", [True, False], ids=["filled", "not filled"])
@pytest.mark.parametrize("doing", ["entering", "closing"])
def test_an_order_the_backend_forgot_is_settled_from_the_positions(
    desk, said, monkeypatch, doing, held
):
    """The backend restarted: it no longer knows the order. After the order's time the positions decide."""
    algo = _open_trade(desk)
    (trade,) = algo.book.trades
    monkeypatch.setattr(ora.OptionRegimeAlgo, "_in_entry_window", lambda self: False)
    trade.status, trade.order_id, trade.order_at = doing, 999, 0.0
    trade.exit_reason = "stop" if doing == "closing" else None
    if doing == "closing":
        held = not held  # a close that filled holds nothing any more
    if not held:
        desk.held.clear()

    async def unknown(order_id):
        return None

    algo.backend.order_status = unknown
    positions = run(algo.backend.option_positions())
    algo.backend.http = desk.make_algo().backend.http
    run(algo._sync_orders(positions))
    if held:
        assert algo.book.trades == [trade] and (trade.status, trade.order_id) == ("open", None)
    else:
        assert algo.book.trades == []
    assert len(desk.all_trades) == 1  # nothing was sent on a guess


def test_units_closed_by_hand_are_no_longer_managed(desk, two_units):
    algo, trade = two_units
    desk.spot = 100.0
    for con in desk.held:
        desk.held[con] = 1 if desk.held[con] > 0 else -1
    run(algo._cycle())
    assert trade.quantity == 1 and trade.status == "open" and len(desk.all_trades) == 1


def test_a_leg_that_cannot_be_unwound_stays_in_the_book(desk, said, monkeypatch, two_units):
    algo, trade = two_units
    long_ = next(leg for leg in trade.legs if leg["action"] == "BUY")
    desk.held[long_["conId"]] = 0

    async def refused(con_id):
        return None, "no quote"

    monkeypatch.setattr(algo.backend, "close_option", refused)
    run(algo._cycle())
    assert algo.book.trades == [trade]  # tried again next cycle
    assert any("error closing" in line and "no quote" in line for line in said)


@pytest.mark.parametrize("what", ["delayed", "one-sided", "not live at all", "positions unread"])
def test_nothing_is_closed_on_quotes_it_cannot_trust(desk, said, monkeypatch, two_units, what):
    algo, trade = two_units  # at its profit target
    orders = len(desk.all_trades)
    real = algo.backend.option_price_legs

    async def priced(*args):
        got, err = await real(*args)
        if what == "delayed":
            got["live"] = False
        if what == "one-sided":
            got["legs"][0]["bid"] = None
        return got, err

    async def unread():
        return None

    monkeypatch.setattr(algo.backend, "option_price_legs", priced)
    if what == "not live at all":
        desk.live = False
    if what == "positions unread":
        monkeypatch.setattr(algo.backend, "option_positions", unread)
    run(algo._cycle())
    assert len(desk.all_trades) == orders and trade.status == "open"


def test_flatten_cancels_an_entry_that_still_works(desk):
    desk.fill = False
    algo = desk.make_algo()
    run(algo._cycle())
    assert algo.book.trades[0].status == "entering"
    run(algo.flatten_owned())
    assert desk.all_trades[0].orderStatus.status == "Cancelled" and len(desk.all_trades) == 1
    assert algo.book.trades == []


def test_flatten_names_what_it_cannot_close_and_keeps_it(desk, said, monkeypatch, two_units):
    algo, trade = two_units
    monkeypatch.setattr(ora, "FLATTEN_WAIT_SECONDS", 0.05)

    async def no_prices(*_):
        return None, "no quotes"

    monkeypatch.setattr(algo.backend, "option_price_legs", no_prices)
    run(algo.flatten_owned())
    assert algo.book.trades == [trade]  # for the next run
    assert any("could not send the flatten close: no quotes" in line for line in said)
    assert any("still open after flatten" in line for line in said)


@pytest.mark.parametrize(
    ("setting", "value", "why"),
    [
        ("MAX_NEW_PER_DAY", 1, "1 new trades today: daily cap reached"),
        ("MAX_OPEN", 1, "1 trades open: cap reached"),
        ("MAX_TOTAL_RISK", 0.0, "total risk cap reached"),
    ],
)
def test_its_caps_stop_new_trades(desk, monkeypatch, setting, value, why):
    algo = _open_trade(desk)
    assert algo._entry_block() is None
    monkeypatch.setattr(ora, setting, value)
    assert why in algo._entry_block()


GOOD = {
    "live": True, "net_mid": -1.0, "net_natural": -0.95, "multiplier": 100, "legs": [{"ratio": 1}, {"ratio": 1}],
    "risk": {"max_loss": 400.0, "max_profit": 100.0},
}  # fmt: skip


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({}, ""),
        ({"live": False}, "option quotes not live"),
        ({"warnings": ["Front expiry is near", "x"]}, "Front expiry is near"),
        ({"risk": {"max_loss": None}}, "no defined max loss"),
        ({"net_mid": None}, "no two-sided quotes on every leg"),
        ({"net_natural": -0.8}, "crossing the spread costs 20% of the premium"),
        ({"risk": {"max_loss": 600.0, "max_profit": 100.0}}, "reward:risk 0.17 below 0.20"),
        ({"net_mid": 1.0, "net_natural": 1.05}, "reward:risk 0.25 below 0.65"),
        ({"net_mid": -0.1, "net_natural": -0.099, "risk": {"max_loss": 40.0, "max_profit": 10.0}}, "too large a share"),
    ],
)  # fmt: skip
def test_what_makes_a_trade_unacceptable(change, why):
    ok, said = ora.OptionRegimeAlgo._acceptable(GOOD | change)
    assert ok is (why == "") and why in said
