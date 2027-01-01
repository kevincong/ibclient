"""Stop fills: where a stock stop stood when it filled, and the quote then (app/core/orders/stop_fills.py)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from backtest import datasets
from backtest.performance import scorecard
from eventkit import Event
from ib_async import (
    CommissionReport,
    Execution,
    Fill,
    LimitOrder,
    Option,
    Order,
    Stock,
    StopOrder,
)

from app.core.ib.ib_connection import ib_connection
from app.core.orders import arrivals, stop_fills
from app.services.orders.order_service import order_service


@pytest.fixture
def streaming(monkeypatch):
    """{conId: ticker} the backend streams (the quote a stop fill reads)."""
    lines: dict = {}
    monkeypatch.setattr(arrivals, "market_data", SimpleNamespace(peek=lambda c: lines.get(c.conId)))
    monkeypatch.setattr(arrivals, "market_depth", SimpleNamespace(peek=lambda c: None))
    return lines


def _ticker(bid, ask, age=0.3):
    return SimpleNamespace(bid=bid, ask=ask, time=datetime.now(UTC) - timedelta(seconds=age))


def _trade(order, contract=None, client_id=1, order_id=7):
    order.clientId, order.orderId = client_id, order_id
    return SimpleNamespace(contract=contract or Stock("TSLA", "SMART", "USD", conId=5), order=order)


def _fill(exec_id="E1", side="SLD", shares=10.0, price=99.9, order_id=7, client_id=1):
    ex = Execution(execId=exec_id, side=side, shares=shares, price=price, orderId=order_id)
    ex.clientId = client_id
    return Fill(Stock("TSLA", "SMART", "USD"), ex, CommissionReport(), None)


def _trail(trail_stop, order_type="TRAIL"):
    o = Order(action="SELL", totalQuantity=10, orderType=order_type, auxPrice=1.5)
    o.trailStopPrice = trail_stop
    return o


def test_a_stop_fill_keeps_its_stop_and_the_quote_streaming_then(streaming):
    streaming[5] = _ticker(99.85, 99.95)
    row = stop_fills.record(_trade(StopOrder("SELL", 10, 100.0)), _fill(price=99.9))
    assert row["stop"] == 100.0 and row["orderType"] == "STP"
    assert (row["bid"], row["ask"], row["quoteSource"]) == (99.85, 99.95, "quote")
    assert row["quoteAgeS"] is not None
    saved = (stop_fills.DIR / f"{datetime.now(stop_fills.NY).date()}.jsonl").read_text()
    assert json.loads(saved)["execId"] == "E1"


def test_a_trail_reads_its_ratcheted_stop_not_the_trailing_amount(streaming):
    # TRAIL's auxPrice is the trailing amount ($1.50): the trigger is trailStopPrice, which
    # IB moves with the price and ib_async copies onto the order on every update.
    row = stop_fills.record(_trade(_trail(102.25)), _fill(price=102.1))
    assert row["stop"] == 102.25 and row["auxPrice"] == 1.5


def test_a_stop_limit_reads_its_stop_and_keeps_its_limit(streaming):
    o = Order(action="SELL", totalQuantity=10, orderType="STP LMT", auxPrice=100.0, lmtPrice=99.5)
    row = stop_fills.record(_trade(o), _fill(price=99.8))
    assert (row["stop"], row["lmtPrice"]) == (100.0, 99.5)


def test_an_adjustable_stop_after_its_conversion_is_still_recorded(streaming):
    # top trade rate's native exit: a stop IB converts to a trail at its trigger; the type IB
    # then reports is not one of the plain stop types, the adjustable-stop fields say what it is
    # IB then reports it as FIX PEGGED with adjustedOrderType echoed as the text 'None' (12-07)
    o = _trail(101.0, order_type="FIX PEGGED")
    o.adjustedOrderType = "None"
    row = stop_fills.record(_trade(o), _fill(price=100.95))
    assert row["stop"] == 101.0 and row["orderType"] == "FIX PEGGED"


def test_an_adjustable_stop_before_its_conversion_is_recorded(streaming):
    o = StopOrder("BUY", 4, 115.5)
    o.adjustedOrderType, o.triggerPrice = "TRAIL", 114.0
    row = stop_fills.record(_trade(o), _fill(side="BOT", price=115.6))
    assert row["stop"] == 115.5 and row["adjustedOrderType"] == "TRAIL"


def _as_tws_echoes(order, trail_stop):
    """A limit / market order as TWS echoes it back (12-07): adjustedOrderType the text 'None', a trailStopPrice
    filled in (a limit's = its limit + $1)."""
    order.adjustedOrderType, order.trailStopPrice = "None", trail_stop
    return order


@pytest.mark.parametrize(
    "order",
    [
        _as_tws_echoes(LimitOrder("BUY", 5, 89.71), 90.71),  # an entry
        _as_tws_echoes(Order(action="BUY", totalQuantity=14, orderType="MKT"), 34.24),  # a close
    ],
)
def test_limit_and_market_fills_as_tws_echoes_them_are_not_stop_fills(streaming, order):
    assert stop_fills.record(_trade(order), _fill(side="BOT")) is None
    assert stop_fills.fields("E1")["stopOrderType"] is None


def test_rows_recorded_before_the_fix_are_not_served_as_stops(streaming):
    stop_fills.DIR.mkdir(parents=True, exist_ok=True)
    day = datetime.now(stop_fills.NY).date()
    rows = [
        {
            "execId": "L1",
            "orderType": "LMT",
            "adjustedOrderType": "None",
            "stop": 53.77,
            "bid": 1,
            "ask": 2,
        },
        {
            "execId": "S1",
            "orderType": "STP",
            "adjustedOrderType": "None",
            "stop": 30.68,
            "bid": 1,
            "ask": 2,
        },
    ]
    (stop_fills.DIR / f"{day}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    stop_fills.clear()
    assert stop_fills.fields("L1") == dict.fromkeys(stop_fills.FIELDS)
    assert stop_fills.fields("S1")["stopPrice"] == 30.68


def test_a_save_drops_stop_fields_saved_on_a_limit_fill(tmp_path):
    t = "2026-12-07T14:30:32+00:00"
    junk = {"execId": "L1", "time": t, "commission": 1.0, "stopOrderType": "LMT", "stopPrice": 53.77,
            "stopBid": 52.8, "stopAsk": 52.85, "stopQuoteAgeS": 0.2}  # fmt: skip
    stop = {"execId": "S1", "time": t, "commission": 1.0, "stopOrderType": "STP", "stopPrice": 30.68,
            "stopBid": 30.62, "stopAsk": 30.65, "stopQuoteAgeS": 0.04}  # fmt: skip
    scorecard.save(str(tmp_path), [junk, stop])
    rows = {e["execId"]: e for e in scorecard.load(str(tmp_path), "2026-12-07")}
    assert all(rows["L1"][k] is None for k in scorecard.STOP_FIELDS)
    assert rows["S1"]["stopPrice"] == 30.68


@pytest.mark.parametrize(
    "order, contract",
    [
        (LimitOrder("SELL", 10, 100.0), None),  # a limit exit: execq measures it by its arrival
        (StopOrder("SELL", 1, 5.0), Option("TSLA", "20261218", 300, "C", "SMART", conId=9)),
    ],
)
def test_other_fills_are_not_stop_fills(streaming, order, contract):
    assert stop_fills.record(_trade(order, contract), _fill()) is None
    assert not stop_fills.DIR.exists()


def test_no_streaming_line_is_an_unknown_quote_never_a_request(streaming):
    row = stop_fills.record(_trade(StopOrder("SELL", 10, 100.0)), _fill())
    assert (row["bid"], row["ask"], row["quoteSource"]) == (None, None, None)


def test_the_handler_never_raises(streaming, caplog):
    stop_fills.on_exec(SimpleNamespace(), SimpleNamespace())  # broken objects: logged only
    assert "stop fill not recorded" in caplog.text


def test_a_disk_error_only_loses_the_file_line(streaming, monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(stop_fills, "DIR", blocker / "stopfills")  # mkdir fails
    stop_fills.on_exec(_trade(StopOrder("SELL", 10, 100.0)), _fill())
    assert stop_fills.fields("E1")["stopPrice"] == 100.0  # kept in memory all the same


def test_executions_carry_the_stop_of_their_fill_and_survive_a_reload(streaming, monkeypatch):
    streaming[5] = _ticker(99.85, 99.95)
    stop_fills.on_exec(_trade(StopOrder("SELL", 10, 100.0)), _fill("E1"))
    stop_fills.clear()  # a backend reload: read back from the day's file
    path = stop_fills.DIR / f"{datetime.now(stop_fills.NY).date()}.jsonl"
    with open(path, "a") as f:
        f.write('{"execId": "E9", "or')  # a torn line from a write in progress

    async def req_executions():
        return [_fill("E1"), _fill("E2", price=101.0)]

    fake = SimpleNamespace(reqExecutionsAsync=req_executions, wrapper=SimpleNamespace(fills={}))
    monkeypatch.setattr(ib_connection, "get_ib", lambda: fake)
    a, b = asyncio.run(order_service.get_executions())
    assert (a["stopOrderType"], a["stopPrice"], a["stopBid"], a["stopAsk"]) == (
        "STP",
        100.0,
        99.85,
        99.95,
    )
    assert all(b[k] is None for k in stop_fills.FIELDS)  # not a stop fill


def test_a_later_save_without_stop_fields_keeps_the_saved_ones(tmp_path):
    row = {
        "execId": "E1",
        "time": "2026-12-07T15:00:00+00:00",
        "commission": 1.0,
        "stopOrderType": "TRAIL",
        "stopPrice": 102.25,
        "stopBid": 102.0,
        "stopAsk": 102.05,
        "stopQuoteAgeS": 0.4,
    }
    scorecard.save(str(tmp_path), [row])
    after_restart = row | {k: None for k in scorecard.STOP_FIELDS}
    scorecard.save(str(tmp_path), [after_restart | {"realizedPNL": -3.0}])
    [saved] = json.loads((tmp_path / "2026-12-07.json").read_text())
    assert saved["stopPrice"] == 102.25 and saved["stopOrderType"] == "TRAIL"
    assert saved["realizedPNL"] == -3.0


def test_the_connection_routes_live_fills_to_the_recorder(streaming, monkeypatch):
    """ib_connection.connect subscribes the recorder to ib_async's live-fill event."""
    import app.core.ib.ib_connection as conn_mod

    class FakeIB:
        def __init__(self):
            for name in ("disconnectedEvent", "errorEvent", "streamErrorEvent", "execDetailsEvent"):
                setattr(self, name, Event(name))

        async def connectAsync(self, **kwargs):
            pass

        def isConnected(self):
            return True

        def reqMarketDataType(self, kind):
            pass

        def managedAccounts(self):
            return ["DU1"]

    monkeypatch.setattr(conn_mod, "IB", FakeIB)
    conn = conn_mod.IBConnection()
    ib = asyncio.run(conn.connect())
    ib.execDetailsEvent.emit(_trade(StopOrder("SELL", 10, 100.0)), _fill("E5"))
    assert stop_fills.fields("E5")["stopPrice"] == 100.0


def test_the_recording_is_in_the_data_catalogue():
    """A data folder without a CATALOG entry is neither listed nor backed up."""
    rows = [d for d in datasets.CATALOG if d.path == "backtest/data/stopfills"]
    assert [d.tier for d in rows] == ["recording"]


def test_a_fill_ib_reports_again_keeps_its_first_row_and_quote(streaming):
    """IB re-sends executions it already reported (after a reconnect, 12-08 20:36): the quote
    streaming then isn't the one at the stop, so the first row stands, in memory and on disk, also
    after a reload."""
    streaming[5] = _ticker(99.85, 99.95)
    first = stop_fills.record(_trade(StopOrder("SELL", 10, 100.0)), _fill("E1"))
    streaming.clear()  # hours later: no line streaming
    again = stop_fills.record(_trade(StopOrder("SELL", 10, 100.0)), _fill("E1"))
    assert again == first and stop_fills.fields("E1")["stopBid"] == 99.85
    stop_fills.clear()  # a backend restart, then IB re-sends the day's executions
    stop_fills.record(_trade(StopOrder("SELL", 10, 100.0)), _fill("E1"))
    assert stop_fills.fields("E1")["stopBid"] == 99.85
    path = stop_fills.DIR / f"{datetime.now(stop_fills.NY).date()}.jsonl"
    assert len(path.read_text().splitlines()) == 1


def test_a_later_save_that_lost_the_stop_quote_keeps_the_saved_one(tmp_path):
    row = {
        "execId": "E1", "time": "2026-12-08T14:34:01+00:00", "commission": 1.0,
        "stopOrderType": "FIX PEGGED", "stopPrice": 91.38, "stopBid": 91.39, "stopAsk": 91.4,
        "stopQuoteAgeS": 0.06,
    }  # fmt: skip
    scorecard.save(str(tmp_path), [row])
    lost = row | {"stopBid": None, "stopAsk": None, "stopQuoteAgeS": None}
    scorecard.save(str(tmp_path), [lost])
    [saved] = json.loads((tmp_path / "2026-12-08.json").read_text())
    assert (saved["stopBid"], saved["stopAsk"]) == (91.39, 91.4)
