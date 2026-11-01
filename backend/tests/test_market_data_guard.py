"""Competing-session guard: when another session on the same IBKR username
(e.g. the mobile app) takes the live market data, the backend notices, quotes
say they aren't live, and the algos stop opening positions and stop acting
on stale prices until live data returns."""

import asyncio
import contextlib
from types import SimpleNamespace

from app.core.ib_connection import IBConnection
from app.services import market_service as market_mod
from app.services.market_service import market_service
from conftest import api_request


def test_competing_session_errors_flip_and_live_quote_restores():
    conn = IBConnection()
    assert conn.market_data_live
    conn._on_error(
        1, 162, "Historical Market Data Service error message:HMDS query returned no data", None
    )
    assert conn.market_data_live, "an unrelated 162 must not count"
    conn._on_error(1, 10197, "No market data during competing live session", None)
    assert not conn.market_data_live
    conn.note_live_data()
    assert conn.market_data_live
    conn._on_error(
        1,
        162,
        "Historical Market Data Service error message:Trading TWS session is connected from a different IP address",
        None,
    )
    assert not conn.market_data_live


def _fake_ticker(data_type, bid, ask, last=None):
    return SimpleNamespace(
        marketDataType=data_type,
        bid=bid,
        ask=ask,
        last=last,
        close=None,
        marketPrice=lambda: last if last is not None else float("nan"),
    )


def _quote_with(monkeypatch, ticker):
    @contextlib.asynccontextmanager
    async def use(contract):
        yield ticker

    async def no_bars(contract):
        return None

    monkeypatch.setattr(market_mod, "market_data", SimpleNamespace(ticker=use))
    monkeypatch.setattr(market_mod, "SNAPSHOT_TIMEOUT", 0.01)
    monkeypatch.setattr(market_service, "_last_bar_close", no_bars)
    return asyncio.run(market_service.get_contract_quote(SimpleNamespace(symbol="AAPL")))


def test_quote_reports_whether_data_is_live(monkeypatch):
    conn = IBConnection()
    conn._on_error(1, 10197, "No market data during competing live session", None)
    monkeypatch.setattr(market_mod, "ib_connection", conn)

    delayed = _quote_with(monkeypatch, _fake_ticker(3, 100.0, 100.1, 100.05))
    assert (delayed["data_type"], delayed["live"]) == ("delayed", False)
    empty = _quote_with(
        monkeypatch, _fake_ticker(1, None, None)
    )  # ib_async's default type, no book
    assert empty["live"] is False and not conn.market_data_live
    live = _quote_with(monkeypatch, _fake_ticker(1, 100.0, 100.1, 100.05))
    assert (live["data_type"], live["live"]) == ("live", True)
    assert conn.market_data_live, "a live quote clears the competing-session flag"


def test_health_reports_market_data_and_probes_for_recovery(monkeypatch):
    import main

    conn = IBConnection()
    conn._on_error(1, 10197, "No market data during competing live session", None)
    monkeypatch.setattr(main, "ib_connection", conn)
    monkeypatch.setattr(IBConnection, "connected", property(lambda self: True))
    monkeypatch.setattr(conn, "ib", SimpleNamespace(managedAccounts=lambda: ["DU1"]), raising=False)
    probes = []

    async def probe(symbol):
        probes.append(symbol)

    monkeypatch.setattr(main.market_service, "get_quote", probe)
    monkeypatch.setattr(main, "_last_data_probe", 0.0)
    body = api_request("GET", "/health").json()
    assert body["market_data"]["live"] is False and body["market_data"]["competing_since"]
    assert probes == ["SPY"]


# --- algos ---


def test_algos_pause_entries_and_software_stops_when_data_not_live(broker, monkeypatch):
    import news_sentiment_algo as nsa
    import top_trade_rate_algo as tt
    from test_algos import FAKE_NOW, _ttr_market

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    monkeypatch.setattr(tt, "REGIME_GATE", False)
    monkeypatch.setattr(tt, "FLOW_CONFIRM", False)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    _ttr_market(broker, ["AAA"])
    logs = []
    algo.backend.log = logs.append

    async def run():
        broker.data_live = False
        await algo.evaluate_candidates(["AAA"])
        assert not broker.orders, "entered on non-live data"
        assert any("NOT live" in m for m in logs)

        # A quote that says it isn't live blocks the entry even if /health lags.
        broker.data_live = True
        algo.backend._data_checked_at = float("-inf")
        broker.quotes["AAA"]["live"] = False
        broker.quotes["AAA"]["data_type"] = "delayed"
        assert not await algo._open_position("AAA", 10, 50.0, 0.02)
        assert not broker.orders

        # Software stop outside RTH holds instead of selling off a stale bid.
        pos = tt.ActivePosition("AAA", 10, 50.0, FAKE_NOW, stop_pct=0.02, soft=True, soft_stop=49.0)
        broker.quotes["AAA"].update(bid=48.0, ask=48.02, last=48.0)
        await algo._manage_soft(pos, "EXT", 10)
        assert pos.shares == 10 and not broker.orders_of("limit", "SELL")
        assert await algo.backend.market_data_live()  # health says live again
        assert any("live again" in m for m in logs)
        await algo.backend.aclose()

    asyncio.run(run())

    # News: no software stop-loss on stale prices.
    monkeypatch.setattr(nsa, "now_ny", lambda: FAKE_NOW)
    news = nsa.NewsSentimentAlgo()
    news.backend.http = broker.client()
    broker.data_live = False
    broker.positions["NEWS"] = {"symbol": "NEWS", "position": 5, "marketPrice": 90.0}

    async def run_news():
        news.active["NEWS"] = nsa.ActivePosition("NEWS", 5, 100.0, FAKE_NOW, high_water=100.0)
        await news._monitor()  # -10%: past the stop, but the data isn't live
        assert "NEWS" in news.active and not broker.orders_of("limit", "SELL")
        await news.backend.aclose()

    asyncio.run(run_news())


def test_soxl_software_stop_holds_on_stale_data(broker, monkeypatch):
    import soxl_soxs_momentum_algo as sx

    algo = sx.SoxlSoxsMomentumAlgo()
    algo.backend.http = broker.client()
    broker.data_live = False

    async def run():
        holding = SimpleNamespace(symbol="SOXL", shares=10, entry_price=30.0)
        assert await algo._stop_breached(holding) is False
        await algo.backend.aclose()

    asyncio.run(run())


def test_delayed_reference_quote_flags_and_frozen_clears():
    """A competing session doesn't always raise 10197: a delayed SPY quote is
    enough. A frozen quote (closed market, our own feed) counts as ours; a
    delayed quote for any other symbol (maybe just unsubscribed) doesn't flag."""
    conn = IBConnection()
    conn.note_quote("XYZ", "delayed", True)
    assert conn.market_data_live
    conn.note_quote("SPY", "delayed-frozen", True)
    assert not conn.market_data_live
    since = conn.data_lost_since
    conn.note_quote("SPY", "delayed", True)  # repeated signal keeps the start time
    assert conn.data_lost_since == since
    conn.note_quote("SPY", "frozen", False)  # no book: proves nothing
    assert not conn.market_data_live
    conn.note_quote("AAPL", "frozen", True)
    assert conn.market_data_live
