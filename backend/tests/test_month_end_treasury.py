"""Month-end Treasury: in at the close of T-3, out at the close of T, once a month."""

import asyncio
from datetime import date, datetime

import month_end_treasury_algo as met
import pytest

from utils.market_hours import NY

SYM = "VGIT"
ENTRY, EXIT = date(2026, 12, 28), date(2026, 12, 31)


def at(day: date, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=NY)


class Desk:
    """The algo on the mocked backend, with a settable clock and a closing auction."""

    def __init__(self, broker, monkeypatch):
        self.broker, self.now = broker, at(ENTRY, 12, 0)
        monkeypatch.setattr(met, "now_ny", lambda: self.now)
        monkeypatch.setattr("utils.client.CANCEL_POLL_SECONDS", 0)
        monkeypatch.setattr("utils.client.CANCEL_CONFIRM_SECONDS", 0.05)
        monkeypatch.setattr("utils.fills.EXIT_FILL_PAUSE", 0)
        self.quote()
        self.start()

    def quote(self, bid=57.00, ask=57.01):
        spread = (ask - bid) / ask
        self.broker.quotes[SYM] = {"bid": bid, "ask": ask, "last": bid, "spread_pct": spread}

    def start(self):  # also a restart: only the files (ledger, day state) carry over
        self.algo = met.MonthEndTreasuryAlgo()
        self.algo.backend.http = self.broker.client()

    def restart(self):
        self.start()
        self.do(self.algo._reconcile)

    def do(self, fn):
        async def run():
            self.algo.backend.http = self.broker.client()
            await fn()

        asyncio.run(run())

    def cycle(self, day, hour, minute, second=0):
        self.now = at(day, hour, minute, second)
        self.do(self.algo._cycle)

    def mocs(self, action=None):
        return self.broker.orders_of("on-close", action)

    def sells(self):
        return self.broker.orders_of("limit", "SELL")

    def auction(self, order, filled=None):
        """The closing auction fills ``filled`` (default all) of an on-close order."""
        filled = order["quantity"] if filled is None else filled
        order["_filled"] = filled
        self.broker.status[order["orderId"]] = "Filled"
        self.broker.open_orders = []
        if filled:
            self.broker._apply_fill(order | {"limit_price": 57.0}, filled)

    def works(self, order):
        self.broker.open_orders = [
            {k: order[k] for k in ("orderId", "symbol", "action", "quantity")}
            | {"orderRef": "algo:month_end_treasury", "secType": "STK"}
        ]

    def buy(self):
        self.cycle(ENTRY, 15, 45, 10)
        self.auction(self.mocs("BUY")[-1])
        self.cycle(ENTRY, 16, 2, 30)

    @property
    def owned(self):
        return self.algo.backend.ledger.shares(SYM)


@pytest.fixture
def desk(broker, monkeypatch):
    return Desk(broker, monkeypatch)


@pytest.mark.parametrize(
    ("day", "entry", "last"),
    [
        (date(2026, 12, 1), ENTRY, EXIT),  # Christmas falls before the window
        (date(2026, 11, 10), date(2026, 11, 24), date(2026, 11, 30)),  # Thanksgiving inside
        (date(2027, 1, 31), date(2027, 1, 26), date(2027, 1, 29)),  # ends on a weekend
        (date(2026, 5, 4), date(2026, 5, 26), date(2026, 5, 29)),  # Memorial Day before it
    ],
)
def test_the_window_counts_trading_days(day, entry, last):
    assert met.holding_window(day) == (entry, last)


def test_a_month_buys_and_sells_in_the_closing_auctions(desk, broker):
    desk.cycle(date(2026, 12, 24), 12, 46)  # T-4
    desk.cycle(ENTRY, 15, 44)
    assert broker.orders == []
    desk.buy()
    (buy,) = desk.mocs()
    assert (buy["action"], buy["quantity"]) == ("BUY", int(9000 // 57.01))
    assert desk.owned == buy["quantity"]
    for day in (ENTRY, date(2026, 12, 29), date(2026, 12, 30)):
        desk.cycle(day, 15, 46)
    desk.cycle(EXIT, 15, 44)
    assert len(broker.orders) == 1  # held, no second buy, no early sell
    desk.cycle(EXIT, 15, 45, 5)
    sell = desk.mocs("SELL")[0]
    assert sell["quantity"] == buy["quantity"]
    desk.works(sell)
    desk.cycle(EXIT, 15, 56)
    desk.auction(sell)
    desk.cycle(EXIT, 16, 0, 40)
    desk.cycle(EXIT, 16, 5)
    desk.cycle(date(2027, 1, 4), 15, 46)
    assert len(broker.orders) == 2 and desk.owned == 0 and broker.positions == {}


def test_an_early_close_moves_the_orders(desk, monkeypatch):
    # November 2025's last session, the 28th, closed at 13:00
    monkeypatch.setattr(met, "holding_window", lambda d, n=3: (date(2025, 11, 28), EXIT))
    desk.cycle(date(2025, 11, 28), 12, 44)
    assert desk.mocs() == []
    desk.cycle(date(2025, 11, 28), 12, 46)
    assert len(desk.mocs("BUY")) == 1


def test_a_restart_before_the_auction_neither_buys_again_nor_loses_the_fill(desk):
    desk.cycle(ENTRY, 15, 45)
    desk.restart()
    desk.cycle(ENTRY, 15, 46)
    assert len(desk.mocs()) == 1
    desk.auction(desk.mocs()[0])
    desk.restart()
    desk.cycle(date(2026, 12, 29), 9, 0)  # down overnight
    assert desk.owned == desk.mocs()[0]["quantity"]


def test_a_fill_is_recognised_when_the_backend_forgot_the_order(desk, broker):
    broker.positions[SYM] = {"symbol": SYM, "position": 20, "avgCost": 57.0}  # bought by hand
    desk.cycle(ENTRY, 15, 45)
    order = desk.mocs()[0]
    broker._apply_fill(order | {"limit_price": 57.0}, order["quantity"])
    broker.orders.clear()  # the backend restarted: GET /orders/{id} is a 404
    desk.cycle(ENTRY, 16, 3)
    assert desk.owned == 0  # one failed read isn't a forgotten order yet
    desk.cycle(ENTRY, 16, 16)
    assert desk.owned == order["quantity"]  # not the 20 bought by hand


@pytest.mark.parametrize("status", ["Inactive", "Cancelled"])
def test_a_refused_entry_skips_the_month(desk, broker, status):
    broker.on_close_status[SYM] = status
    for minute in (45, 46, 48):
        desk.cycle(ENTRY, 15, minute)
    desk.cycle(ENTRY, 16, 20)
    desk.cycle(date(2026, 12, 29), 15, 46)
    assert len(desk.mocs()) == 1 and desk.sells() == [] and desk.owned == 0


def test_an_unfilled_entry_is_cancelled_after_the_close(desk, broker):
    desk.cycle(ENTRY, 15, 45)
    desk.cycle(ENTRY, 16, 5)
    assert broker.cancelled == []  # its report may still come
    desk.cycle(ENTRY, 16, 16)
    assert broker.cancelled == [desk.mocs()[0]["orderId"]] and desk.owned == 0


def test_no_entry_without_live_data(desk, broker):
    broker.data_live = False
    desk.cycle(ENTRY, 15, 46)
    assert broker.orders == []


def test_no_entry_after_the_cutoff(desk, broker):
    desk.cycle(ENTRY, 15, 50)
    assert broker.orders == []


def test_shares_held_by_hand_are_not_taken_for_a_lost_entry(desk, broker):
    broker.positions[SYM] = {"symbol": SYM, "position": 200, "avgCost": 57.0}
    desk.cycle(ENTRY, 15, 45)
    broker.orders.clear()  # the backend restarted, and the auction filled nothing
    desk.cycle(ENTRY, 16, 16)
    assert desk.owned == 0


def test_no_entry_when_its_record_cannot_be_saved(desk, broker, monkeypatch):
    monkeypatch.setattr(desk.algo._state, "save", lambda *a, **k: False)
    desk.cycle(ENTRY, 15, 46)
    assert broker.orders == []


def test_a_refused_exit_sells_with_a_limit(desk, broker):
    desk.buy()
    broker.on_close_status[SYM] = "Inactive"
    desk.cycle(EXIT, 15, 45)
    desk.cycle(EXIT, 15, 46)
    (sell,) = desk.sells()
    assert sell["quantity"] == desk.mocs("BUY")[0]["quantity"] and broker.positions == {}
    desk.cycle(EXIT, 15, 47)
    assert len(desk.sells()) == 1 and desk.owned == 0


def test_an_exit_the_auction_left_is_cancelled_then_sold(desk, broker):
    desk.buy()
    desk.cycle(EXIT, 15, 45)
    moc = desk.mocs("SELL")[0]
    desk.works(moc)
    desk.cycle(EXIT, 16, 1)
    assert desk.sells() == [] and broker.cancelled == []
    desk.quote(56.5, 57.5)  # too wide after hours
    desk.cycle(EXIT, 16, 3)
    assert broker.cancelled == [moc["orderId"]] and desk.sells() == []
    broker.open_orders = []
    desk.quote()
    desk.cycle(EXIT, 16, 4)
    assert len(desk.sells()) == 1 and broker.positions == {}


def test_an_exit_order_never_gets_a_second_one_beside_it(desk, broker):
    desk.buy()
    desk.cycle(EXIT, 15, 45)
    desk.works(desk.mocs("SELL")[0])
    desk.restart()
    desk.cycle(EXIT, 15, 46)
    broker.open_orders_fail = 1  # unreadable: it may still be working
    desk.cycle(EXIT, 16, 5)
    assert len(desk.mocs("SELL")) == 1 and desk.sells() == []


def test_a_missed_exit_is_sold_in_the_next_session(desk, broker):
    desk.buy()
    desk.restart()
    desk.cycle(date(2027, 1, 1), 12, 0)  # closed
    assert desk.sells() == []
    desk.cycle(date(2027, 1, 4), 9, 31)
    assert len(desk.sells()) == 1 and desk.owned == 0


def test_shares_bought_by_hand_are_never_sold(desk, broker):
    broker.positions[SYM] = {"symbol": SYM, "position": 50, "avgCost": 57.0}
    desk.cycle(EXIT, 15, 46)
    assert broker.orders == []
    desk.buy()
    desk.cycle(EXIT, 15, 46)
    assert desk.mocs("SELL")[0]["quantity"] == desk.mocs("BUY")[0]["quantity"]


def test_flatten_cancels_the_closing_order_and_sells_only_its_shares(desk, broker):
    desk.buy()
    broker.positions[SYM]["position"] += 7
    desk.cycle(EXIT, 15, 45)
    moc = desk.mocs("SELL")[0]
    desk.works(moc)
    desk.do(desk.algo.flatten_owned)
    assert broker.cancelled == [moc["orderId"]]
    assert desk.sells()[0]["quantity"] == moc["quantity"] and broker.positions[SYM]["position"] == 7


def _unreadable(desk, times):
    """The open-orders list fails ``times`` reads, then answers."""
    real, left = desk.algo.backend.open_orders, [times]

    async def read():
        if left[0]:
            left[0] -= 1
            return None
        return await real()

    desk.algo.backend.open_orders = read


def _cancel_ends(desk, how):
    async def confirmed(order_id, symbol="", held=0.0):
        return how

    desk.algo.backend.cancel_confirmed = confirmed


@pytest.fixture
def no_pause(monkeypatch):
    monkeypatch.setattr(met, "FLATTEN_PAUSE", 0)


def test_flatten_never_sells_beside_a_closing_order_it_cant_see(desk, broker, no_pause, capsys):
    desk.buy()
    desk.cycle(EXIT, 15, 45)
    desk.works(desk.mocs("SELL")[0])
    _unreadable(desk, 99)
    desk.do(desk.algo.flatten_owned)
    assert desk.sells() == [] and "flatten error" in capsys.readouterr().out


@pytest.mark.parametrize("how", ["unknown", "filled"])
def test_flatten_never_sells_beside_a_closing_order_not_known_gone(desk, broker, no_pause, how):
    desk.buy()
    desk.cycle(EXIT, 15, 45)
    desk.works(desk.mocs("SELL")[0])
    _cancel_ends(desk, how)
    desk.do(desk.algo.flatten_owned)
    assert desk.sells() == []


def test_flatten_asks_again_and_then_sells(desk, broker, no_pause):
    desk.buy()
    desk.cycle(EXIT, 15, 45)
    moc = desk.mocs("SELL")[0]
    desk.works(moc)
    _unreadable(desk, 2)
    desk.do(desk.algo.flatten_owned)
    assert broker.cancelled == [moc["orderId"]] and len(desk.sells()) == 1


def test_flatten_cancels_an_entry_it_couldnt_see_at_first(desk, broker, no_pause):
    """Nothing is held yet, so the flatten counted as finished and the algo exited, with the
    entry still on its way into the auction."""
    desk.cycle(ENTRY, 15, 45)
    entry = desk.mocs("BUY")[0]
    desk.works(entry)
    _unreadable(desk, 2)
    desk.do(desk.algo.flatten_owned)
    assert broker.cancelled == [entry["orderId"]]


def test_flatten_just_after_the_auction_sells_what_it_bought(desk, broker, no_pause):
    """16:01: filled, not booked yet (that waits until 16:02), so the shares weren't the algo's."""
    desk.cycle(ENTRY, 15, 45)
    entry = desk.mocs("BUY")[0]
    desk.auction(entry)
    desk.now = at(ENTRY, 16, 1)
    desk.do(desk.algo.flatten_owned)
    assert [o["quantity"] for o in desk.sells()] == [entry["quantity"]]


def test_the_exit_line_carries_ibs_realized_pnl(desk, broker, capsys):
    """After both commissions, in the words scripts/pnl_check.py sums."""
    desk.buy()
    desk.cycle(EXIT, 15, 45)
    sell = desk.mocs("SELL")[0]
    broker.executions = [
        {"symbol": SYM, "side": "SLD", "shares": sell["quantity"], "price": 57.1, "secType": "STK"}
        | {"orderId": sell["orderId"], "realizedPNL": 12.34, "orderRef": "algo:month_end_treasury"}
    ]
    desk.auction(sell)
    desk.cycle(EXIT, 16, 0, 40)
    (line,) = [x for x in capsys.readouterr().out.splitlines() if "SOLD" in x]
    assert "closed" in line and "realized=+12.34" in line
    desk.cycle(EXIT, 16, 3)
    assert "SOLD" not in capsys.readouterr().out  # booked once
