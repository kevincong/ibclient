"""Competing-session guard: when another session on the same IBKR username
(e.g. the mobile app) takes the live market data, the backend notices, quotes
say they aren't live, and the algos stop opening positions and stop acting
on stale prices until live data returns."""

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from app.core.ib.ib_connection import IBConnection
from app.services.market import market_service as market_mod
from app.services.market.market_service import market_service
from conftest import api_request

# 10197 counts only for a request ib_async still tracks (it has a contract).
SPY_CONTRACT = SimpleNamespace(symbol="SPY", conId=756733)


def test_competing_session_errors_flip_and_live_quote_restores():
    conn = IBConnection()
    assert conn.market_data_live
    conn._on_error(
        1, 162, "Historical Market Data Service error message:HMDS query returned no data", None
    )
    assert conn.market_data_live, "an unrelated 162 must not count"
    conn._on_error(1, 10197, "No market data during competing live session", SPY_CONTRACT)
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


def test_10197_off_the_reference_request_is_only_a_hint():
    """IB also answers a market-data request we cancelled ~10 s earlier with
    10197 (contract None: ib_async has ended it). Seen on paper 2026-11-18:
    rotating quotes flipped the flag every ~10 s with every quote live. Any
    10197 not on SPY's own live request only asks for a check."""
    conn = IBConnection()
    hints = []
    conn.data_suspect_callbacks.append(lambda: hints.append(1))
    conn._on_error(7, 10197, "No market data during competing live session", None)
    other = SimpleNamespace(symbol="NRXP", conId=1)
    conn._on_error(8, 10197, "No market data during competing live session", other)
    assert conn.market_data_live and conn.data_lost_reasons == set()
    assert len(hints) == 2
    conn._on_error(9, 10197, "No market data during competing live session", SPY_CONTRACT)
    assert not conn.market_data_live
    conn._on_error(10, 10197, "No market data during competing live session", None)
    assert len(hints) == 2, "no hint while already lost"


def _confirm_with(monkeypatch, quote, competing_on_spy=False):
    """A live feed gets a hint; the confirmation probe re-requests SPY."""
    from app.services.market import data_feed

    conn = IBConnection()
    monkeypatch.setattr(data_feed, "ib_connection", conn)
    monkeypatch.setattr(data_feed, "PROBE_SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(data_feed, "_last_confirm", float("-inf"))
    monkeypatch.setattr(data_feed, "_confirm_task", None)
    dropped = []
    monkeypatch.setattr(data_feed.market_data, "drop_idle", lambda c: dropped.append(c.symbol))

    async def stock(symbol, exchange="SMART"):
        return SimpleNamespace(conId=1, symbol=symbol)

    async def get_quote(symbol):
        if competing_on_spy:
            conn._on_error(2, 10197, "No market data during competing live session", SPY_CONTRACT)
        if quote.get("data_type") == "delayed":
            conn.note_quote("SPY", "delayed", True)
        return quote

    async def get_history(*args):
        return []

    monkeypatch.setattr(data_feed.contracts, "stock", stock)
    monkeypatch.setattr(data_feed.market_service, "get_quote", get_quote)
    monkeypatch.setattr(data_feed.market_service, "get_history", get_history)

    async def run():
        data_feed.confirm_suspect()
        data_feed.confirm_suspect()  # a second hint right away: rate-limited
        await data_feed._confirm_task

    asyncio.run(run())
    return conn, dropped


def test_confirmation_probe_keeps_a_stray_hint_from_pausing(monkeypatch):
    live = {"symbol": "SPY", "bid": 700.0, "ask": 700.02, "data_type": "live", "live": True}
    conn, dropped = _confirm_with(monkeypatch, live)
    assert conn.market_data_live
    assert dropped == ["SPY"], "one fresh SPY request, not two"


def test_confirmation_probe_flags_a_real_competing_session(monkeypatch):
    conn, _ = _confirm_with(monkeypatch, _QUIET_QUOTE, competing_on_spy=True)
    assert not conn.market_data_live and conn.data_lost_reasons == {"quotes"}
    delayed = {"symbol": "SPY", "bid": 700.0, "ask": 700.2, "data_type": "delayed", "live": False}
    conn, _ = _confirm_with(monkeypatch, delayed)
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
    conn._on_error(1, 10197, "No market data during competing live session", SPY_CONTRACT)
    monkeypatch.setattr(market_mod, "ib_connection", conn)

    delayed = _quote_with(monkeypatch, _fake_ticker(3, 100.0, 100.1, 100.05))
    assert (delayed["data_type"], delayed["live"]) == ("delayed", False)
    empty = _quote_with(
        monkeypatch, _fake_ticker(1, None, None)
    )  # ib_async's default type, no book
    assert empty["live"] is False and not conn.market_data_live
    assert empty["data_type"] == "none", "no prices: ib_async's default type isn't a live feed"
    empty_delayed = _quote_with(monkeypatch, _fake_ticker(3, None, None))
    assert empty_delayed["data_type"] == "none"
    one_sided = _quote_with(monkeypatch, _fake_ticker(1, 100.0, None))
    assert (one_sided["data_type"], one_sided["live"]) == ("live", False)
    last_only = _quote_with(monkeypatch, _fake_ticker(4, None, None, 100.05))
    assert last_only["data_type"] == "delayed-frozen"
    live = _quote_with(monkeypatch, _fake_ticker(1, 100.0, 100.1, 100.05))
    assert (live["data_type"], live["live"]) == ("live", True)
    assert conn.market_data_live, "a live quote clears the competing-session flag"


def test_health_reports_market_data_and_probes_for_recovery(monkeypatch):
    from app.api import health
    from app.services.market import data_feed

    conn = IBConnection()
    conn.server_connected = True  # TWS linked to IB's servers (a fresh object starts unlinked)
    conn._on_error(1, 10197, "No market data during competing live session", SPY_CONTRACT)
    monkeypatch.setattr(health, "ib_connection", conn)
    monkeypatch.setattr(data_feed, "ib_connection", conn)
    monkeypatch.setattr(IBConnection, "connected", property(lambda self: True))
    ib = SimpleNamespace(
        managedAccounts=lambda: ["DU1"], client=SimpleNamespace(serverVersion=lambda: 228)
    )
    monkeypatch.setattr(conn, "ib", ib, raising=False)
    probes = []

    async def probe():
        probes.append("SPY")

    monkeypatch.setattr(data_feed, "probe", probe)
    monkeypatch.setattr(data_feed, "_last_probe", 0.0)
    body = api_request("GET", "/health").json()
    assert body["market_data"]["live"] is False and body["market_data"]["competing_since"]
    assert body["server_version"] == 228
    assert probes == ["SPY"]


def test_health_market_data_not_live_without_a_link_to_ib(monkeypatch):
    """TWS down, or TWS cut off from IB's servers (1100): nothing is live,
    even though no competing session was ever seen."""
    from app.api import health
    from app.services.market import data_feed

    conn = IBConnection()
    assert conn.market_data_live  # the competing-session flag alone says live
    monkeypatch.setattr(health, "ib_connection", conn)
    monkeypatch.setattr(data_feed, "ib_connection", conn)

    monkeypatch.setattr(IBConnection, "connected", property(lambda self: False))
    md = api_request("GET", "/health").json()["market_data"]
    assert md["live"] is False and md["blocked"] == ["tws"] and md["competing_since"] is None

    monkeypatch.setattr(IBConnection, "connected", property(lambda self: True))
    monkeypatch.setattr(conn, "ib", SimpleNamespace(managedAccounts=lambda: ["DU1"]), raising=False)
    monkeypatch.setattr(data_feed, "probe_due", lambda: False)
    conn.server_connected = False
    md = api_request("GET", "/health").json()["market_data"]
    assert md["live"] is False and md["blocked"] == ["ib_server"]

    conn.server_connected = True
    md = api_request("GET", "/health").json()["market_data"]
    assert md["live"] is True and md["blocked"] == []


# --- algos ---


def test_algos_pause_entries_and_software_stops_when_data_not_live(broker, monkeypatch):
    import news_sentiment_algo as nsa
    import top_trade_rate_algo as tt

    from tests.algo_shared.test_algos import FAKE_NOW, _ttr_market

    monkeypatch.setattr(tt, "now_ny", lambda: FAKE_NOW)
    algo = tt.TopTradeRateAlgo()
    algo.backend.http = broker.client()
    _ttr_market(broker, ["AAA"])
    logs = []
    algo.backend.log = logs.append

    async def run():
        broker.data_live = False
        await algo.refresh_watch(["AAA"])
        assert not algo.watching and not broker.orders, "entered on non-live data"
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
    news.backend.ledger.add("NEWS", 5)  # its own buy (the monitor reads owned positions)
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


# --- recovery: subscriptions IB rejected must be re-requested ---


def test_warning_165_counts_as_competing():
    conn = IBConnection()
    conn._on_error(
        1,
        165,
        "Historical Market Data Service query message:Trading TWS session is connected from a different IP address",
        None,
    )
    assert not conn.market_data_live


def _fresh_pool(monkeypatch):
    from app.core.ib import market_data as md
    from tests.server.test_robustness import FakeMktIB

    ib = FakeMktIB()
    monkeypatch.setattr(md.ib_connection, "get_ib", lambda: ib)
    monkeypatch.setattr(md.market_data, "linger", 60.0)  # longer than any probe interval
    monkeypatch.setattr(md.market_data, "_subs", {})
    return md, ib


def test_restored_feed_resubscribes_everything(monkeypatch):
    """When the live feed comes back, every pooled subscription (possibly
    one IB rejected with 10197) is cancelled so the next use re-requests it."""
    md, ib = _fresh_pool(monkeypatch)
    from tests.server.test_robustness import SPY

    conn = md.ib_connection
    monkeypatch.setattr(conn, "data_competing_at", 1.0)
    monkeypatch.setattr(conn, "data_lost_since", 1.0)
    monkeypatch.setattr(conn, "live_data_at", None)

    async def run():
        async with md.market_data.ticker(SPY):
            pass  # idle now, lingering
        assert ib.subscribed == [(SPY.conId, "236")] and ib.cancelled == []
        conn.note_live_data()  # feed restored -> drop_all hook
        assert ib.cancelled == [SPY.conId]
        async with md.market_data.ticker(SPY):
            pass
        assert len(ib.subscribed) == 2, "next use must be a fresh request"
        md.market_data.drop_all()

    asyncio.run(run())


def test_probe_uses_a_fresh_subscription_while_lost(monkeypatch):
    """While the feed is lost each probe re-requests SPY instead of re-reading
    a lingering subscription IB already rejected."""
    from app.services.market import data_feed as main  # the probe lives here now

    md, ib = _fresh_pool(monkeypatch)
    from tests.server.test_robustness import SPY

    conn = md.ib_connection
    monkeypatch.setattr(conn, "data_competing_at", 1.0)
    monkeypatch.setattr(conn, "live_data_at", None)

    async def stock(symbol, exchange="SMART"):
        return SPY

    async def quote(symbol):
        async with md.market_data.ticker(SPY):
            pass

    monkeypatch.setattr(main.contracts, "stock", stock)
    monkeypatch.setattr(main.market_service, "get_quote", quote)

    monkeypatch.setattr(main, "PROBE_SETTLE_SECONDS", 0.0)

    async def no_history(*args):
        return []

    monkeypatch.setattr(main.market_service, "get_history", no_history)

    async def run():
        await main.probe()
        await main.probe()
        md.market_data.drop_all()

    asyncio.run(run())
    assert len(ib.subscribed) == 2 and ib.cancelled[:1] == [SPY.conId]


def _probe_with(monkeypatch, quote, competing_during_probe=False, history_blocked=False):
    from app.services.market import data_feed as main

    conn = IBConnection()
    conn._on_error(1, 10197, "No market data during competing live session", SPY_CONTRACT)
    monkeypatch.setattr(main, "ib_connection", conn)
    monkeypatch.setattr(main, "PROBE_SETTLE_SECONDS", 0.01)

    async def stock(symbol, exchange="SMART"):
        return SimpleNamespace(conId=1, symbol=symbol)

    async def get_quote(symbol):
        if competing_during_probe:
            conn._on_error(2, 10197, "No market data during competing live session", SPY_CONTRACT)
        return quote

    async def get_history(*args):
        if history_blocked:
            conn._on_error(
                3,
                165,
                "query message:Trading TWS session is connected from a different IP address",
                None,
            )
        return []

    monkeypatch.setattr(main.contracts, "stock", stock)
    monkeypatch.setattr(main.market_service, "get_quote", get_quote)
    monkeypatch.setattr(main.market_service, "get_history", get_history)
    asyncio.run(main.probe())
    return conn


_QUIET_QUOTE = {"symbol": "SPY", "bid": None, "ask": None, "data_type": "none", "live": False}


def test_probe_recovers_between_sessions_without_a_live_tick(monkeypatch):
    """Sunday evening: the other session has let go, but there's no live
    tick to prove it. A fresh request with no competing signal and no delayed
    data counts as recovered."""
    assert _probe_with(monkeypatch, _QUIET_QUOTE).market_data_live


def test_probe_stays_lost_under_real_competition(monkeypatch):
    delayed = {
        "symbol": "SPY",
        "bid": 757.0,
        "ask": 757.2,
        "data_type": "delayed-frozen",
        "live": False,
    }
    assert not _probe_with(monkeypatch, delayed).market_data_live
    assert not _probe_with(monkeypatch, _QUIET_QUOTE, competing_during_probe=True).market_data_live


def test_probe_stays_lost_while_history_is_blocked(monkeypatch):
    """The other session may stop pulling quotes but stay logged in: IB then
    still refuses historical data / the scanner, so it isn't recovered."""
    conn = _probe_with(monkeypatch, _QUIET_QUOTE, history_blocked=True)
    assert not conn.market_data_live and "historical" in conn.data_lost_reasons


def test_empty_delayed_quote_between_sessions_is_not_competition(monkeypatch):
    """Sunday evening, nobody else logged in: IB labels SPY "delayed" but
    sends no prices (bid/ask -1). That must neither flag nor block recovery;
    only delayed prices do."""
    conn = IBConnection()
    conn.note_quote("SPY", "delayed", False)
    assert conn.market_data_live
    empty_delayed = {
        "symbol": "SPY",
        "bid": None,
        "ask": None,
        "data_type": "delayed",
        "live": False,
    }
    assert _probe_with(monkeypatch, empty_delayed).market_data_live


def test_quote_fallback_close_is_cached(monkeypatch):
    """The bar-close fallback asks IB once per contract a minute, however
    often quotes are polled, and concurrent callers share one request."""
    service = market_mod.MarketService()
    calls = []
    now = {"t": 1000.0}
    monkeypatch.setattr(market_mod.time, "monotonic", lambda: now["t"])

    async def history(contract, *args, **kwargs):
        calls.append(contract.symbol)
        await asyncio.sleep(0)
        return [{"close": 10.0}, {"close": float("nan")}] if contract.symbol == "AAA" else []

    monkeypatch.setattr(service, "get_contract_history", history)
    aaa, bbb = SimpleNamespace(symbol="AAA", conId=1), SimpleNamespace(symbol="BBB", conId=2)

    async def run():
        assert await asyncio.gather(*(service._last_bar_close(aaa) for _ in range(3))) == [10.0] * 3
        assert await service._last_bar_close(bbb) is None
        now["t"] += 30
        assert await service._last_bar_close(aaa) == 10.0
        assert await service._last_bar_close(bbb) is None  # no bars: cached too
        assert calls == ["AAA", "BBB"]
        now["t"] += market_mod.LAST_CLOSE_CACHE_SECONDS
        await service._last_bar_close(aaa)
        assert calls == ["AAA", "BBB", "AAA"]

    asyncio.run(run())


def test_quote_fallback_failure_is_not_cached(monkeypatch):
    service = market_mod.MarketService()
    calls = []

    async def history(contract, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("IB timed out")
        return [{"close": 5.0}]

    monkeypatch.setattr(service, "get_contract_history", history)
    contract = SimpleNamespace(symbol="AAA", conId=1)

    async def run():
        with contextlib.suppress(TimeoutError):
            await service._last_bar_close(contract)
        assert await service._last_bar_close(contract) == 5.0
        assert len(calls) == 2

    asyncio.run(run())


def test_adjusted_history_asks_ib_for_adjusted_last(monkeypatch):
    service = market_mod.MarketService()
    seen = {}

    async def stock(symbol):
        return SimpleNamespace(symbol=symbol, conId=1)

    async def history(contract, bar_size, duration, use_rth, what="TRADES", end=""):
        seen.update(what=what, end=end, bar_size=bar_size)
        return [{"close": 91.5}]

    monkeypatch.setattr(market_mod.contracts, "stock", stock)
    monkeypatch.setattr(service, "get_contract_history", history)
    assert asyncio.run(service.get_history("BIL", "1 day", "1 Y", True, adjusted=True)) == [
        {"close": 91.5}
    ]
    assert seen == {"what": "ADJUSTED_LAST", "end": "", "bar_size": "1 day"}
    asyncio.run(service.get_history("BIL", "1 day", "1 Y", True))
    assert seen["what"] == "TRADES"


def test_quote_history_asks_ib_for_bid_ask(monkeypatch):
    from app.core.errors import BadRequestError

    service, seen = market_mod.MarketService(), {}

    async def stock(symbol):
        return SimpleNamespace(symbol=symbol, conId=1)

    async def history(contract, bar_size, duration, use_rth, what="TRADES", end=""):
        seen.update(what=what, end=end)
        return []

    monkeypatch.setattr(market_mod.contracts, "stock", stock)
    monkeypatch.setattr(service, "get_contract_history", history)
    monkeypatch.setattr(market_service, "get_history", service.get_history)
    assert api_request("GET", "/market/history/spy?quotes=true").status_code == 200
    assert seen == {"what": "BID_ASK", "end": ""}
    api_request("GET", "/market/history/spy")
    assert seen["what"] == "TRADES"
    asyncio.run(service.get_history("SPY", "1 min", "5 D", False, end="2026-11-20", quotes=True))
    assert seen["what"] == "BID_ASK" and seen["end"]  # unlike adjusted bars, these page back
    for extra in ({"adjusted": True}, {"index": "CBOE"}):
        with pytest.raises(BadRequestError):
            asyncio.run(service.get_history("SPY", quotes=True, **extra))


def test_adjusted_history_cannot_page_back():
    from app.core.errors import BadRequestError

    with contextlib.suppress(BadRequestError):
        asyncio.run(market_mod.MarketService().get_history("BIL", adjusted=True, end="2026-11-01"))
        raise AssertionError("adjusted + end must be refused")


def test_history_route_passes_adjusted(monkeypatch):
    seen = {}

    async def get_history(
        symbol, bar_size, duration, use_rth, end, adjusted, index=None, quotes=False
    ):
        seen.update(symbol=symbol, adjusted=adjusted, end=end)
        return []

    monkeypatch.setattr(market_service, "get_history", get_history)
    r = api_request("GET", "/market/history/bil?bar_size=1%20day&adjusted=true")
    assert r.status_code == 200 and r.json()["success"]
    assert seen == {"symbol": "BIL", "adjusted": True, "end": None}


def test_index_history_uses_an_index_contract(monkeypatch):
    service = market_mod.MarketService()
    seen = {}

    async def index(symbol, exchange):
        seen.update(index=(symbol, exchange))
        return SimpleNamespace(symbol=symbol, conId=2)

    async def stock(symbol):
        raise AssertionError("an index must not be looked up as a stock")

    async def history(contract, bar_size, duration, use_rth, what="TRADES", end=""):
        seen.update(what=what, conId=contract.conId)
        return [{"close": 12.2}]

    monkeypatch.setattr(market_mod.contracts, "index", index)
    monkeypatch.setattr(market_mod.contracts, "stock", stock)
    monkeypatch.setattr(service, "get_contract_history", history)
    rows = asyncio.run(service.get_history("VIX", "1 day", "20 Y", True, index="cboe"))
    assert rows == [{"close": 12.2}]
    assert seen == {"index": ("VIX", "CBOE"), "what": "TRADES", "conId": 2}


def test_index_history_has_no_adjusted_bars():
    from app.core.errors import BadRequestError

    with contextlib.suppress(BadRequestError):
        asyncio.run(market_mod.MarketService().get_history("VIX", adjusted=True, index="CBOE"))
        raise AssertionError("index + adjusted must be refused")


def test_index_contract_is_qualified_on_its_exchange_and_cached(monkeypatch):
    from app.core.errors import NotFoundError
    from app.core.ib import contracts as contracts_mod

    asked = []

    async def qualify(contract):
        asked.append((contract.secType, contract.symbol, contract.exchange))
        if contract.symbol != "NOPE":
            contract.conId = 13455763

    ib = SimpleNamespace(qualifyContractsAsync=qualify)
    monkeypatch.setattr(contracts_mod.ib_connection, "get_ib", lambda: ib)
    cache = contracts_mod.ContractCache()
    first = asyncio.run(cache.index("VIX"))
    assert first.conId == 13455763 and asyncio.run(cache.index("VIX")) is first
    assert asked == [("IND", "VIX", "CBOE")]
    with contextlib.suppress(NotFoundError):
        asyncio.run(cache.index("NOPE"))
        raise AssertionError("an unknown index must be a 404")


def test_contract_lookups_fail_at_once_while_tws_has_lost_ibs_servers(monkeypatch):
    """12-12: TWS lost IB's servers for hours (Saturday); every quote poll of a symbol not yet cached
    sent a contract lookup that waited its 15 s and was abandoned (~4,900 in 2.5 h). Without the
    servers a lookup can't be answered: a 503 at once, no request. A cached contract needs none."""
    from app.core.errors import NotConnectedError
    from app.core.ib import contracts as contracts_mod

    asked = []

    async def qualify(contract):
        asked.append(contract.symbol)
        contract.conId = 1

    async def details(contract):
        asked.append(contract.symbol)
        return []

    ib = SimpleNamespace(qualifyContractsAsync=qualify, reqContractDetailsAsync=details)
    monkeypatch.setattr(contracts_mod.ib_connection, "get_ib", lambda: ib)
    cache = contracts_mod.ContractCache()
    held = asyncio.run(cache.stock("SPY"))  # cached while the servers were there
    monkeypatch.setattr(contracts_mod.ib_connection, "server_connected", False)
    for lookup in (
        lambda: cache.stock("AAA"),
        lambda: cache.index("VIX"),
        lambda: cache.options("AAA", [("20270115", 100.0, "C")]),
        lambda: cache.expiry_strikes("AAA", "20270115"),
    ):
        with pytest.raises(NotConnectedError, match="contract lookups are unavailable"):
            asyncio.run(lookup())
    assert asked == ["SPY"], "asked IB without its servers"
    assert asyncio.run(cache.stock("SPY")) is held  # the cache still answers
    monkeypatch.setattr(contracts_mod.ib_connection, "server_connected", True)
    asyncio.run(cache.stock("AAA"))
    assert asked == ["SPY", "AAA"]


def test_history_route_passes_index(monkeypatch):
    seen = {}

    async def get_history(
        symbol, bar_size, duration, use_rth, end, adjusted, index=None, quotes=False
    ):
        seen.update(symbol=symbol, index=index)
        return []

    monkeypatch.setattr(market_service, "get_history", get_history)
    r = api_request("GET", "/market/history/vix3m?bar_size=1%20day&index=CBOE")
    assert r.status_code == 200 and r.json()["success"]
    assert seen == {"symbol": "VIX3M", "index": "CBOE"}
    assert api_request("GET", "/market/history/vix?index=C;1").status_code == 422


# --- a connected TWS that stops answering ---


class _FakeIB:
    """reqCurrentTimeAsync answers, or never does (a hung TWS keeps its socket open)."""

    def __init__(self):
        self.hung = True
        self.asked = 0

    def reqCurrentTimeAsync(self):
        self.asked += 1
        fut = asyncio.get_running_loop().create_future()
        if not self.hung:
            fut.set_result(0)
        return fut

    def managedAccounts(self):
        return ["DU1"]


def _hung_conn(monkeypatch):
    from app.core.ib import ib_connection as icm
    from app.services.market import data_feed

    monkeypatch.setattr(icm, "HEARTBEAT_TIMEOUT", 0.01)
    monkeypatch.setattr(IBConnection, "connected", property(lambda self: True))
    conn = IBConnection()
    conn.ib = _FakeIB()
    conn.server_connected = True
    monkeypatch.setattr(data_feed, "ib_connection", conn)
    return conn


def test_a_hung_tws_is_not_live_until_it_answers_again(monkeypatch):
    from app.api import health
    from app.services.market import data_feed

    conn = _hung_conn(monkeypatch)
    monkeypatch.setattr(health, "ib_connection", conn)
    monkeypatch.setattr(data_feed, "probe_due", lambda: False)

    assert asyncio.run(conn.heartbeat()) is False
    assert conn.responsive  # one miss can be a slow moment
    assert asyncio.run(conn.heartbeat()) is False
    assert not conn.responsive
    md = api_request("GET", "/health").json()["market_data"]
    assert md["live"] is False and md["blocked"] == ["tws_unresponsive"]

    conn.ib.hung = False
    assert asyncio.run(conn.heartbeat()) is True
    md = api_request("GET", "/health").json()["market_data"]
    assert md["live"] is True and md["blocked"] == []


def test_the_probe_skips_its_requests_and_comes_back_sooner_while_tws_does_not_answer(monkeypatch):
    from app.services.market import data_feed

    conn = _hung_conn(monkeypatch)
    asked = []

    async def get_quote(symbol):
        asked.append(symbol)
        return {}

    monkeypatch.setattr(data_feed.market_service, "get_quote", get_quote)
    asyncio.run(data_feed.probe())
    assert asked == [] and conn.heartbeat_misses == 1
    monkeypatch.setattr(data_feed, "_last_probe", 100.0)
    monkeypatch.setattr(data_feed.time, "monotonic", lambda: 120.0)
    assert data_feed.probe_due()  # 15 s after a miss, not the live feed's 60 s


def test_a_new_session_starts_responsive():
    conn = IBConnection()
    conn.heartbeat_misses, conn.unresponsive_since = 5, 1.0
    conn.note_heartbeat(True)
    assert conn.responsive and conn.heartbeat_misses == 0


def test_the_probe_slows_down_while_tws_has_lost_ibs_servers(monkeypatch):
    """12-10 00:15-07:35 TWS was cut off from IB's servers: the 15 s probe's SPY history timed out each
    time and its cancel drew error 366 (~500 an hour). While that link is down it probes every 5 min;
    back to 15 s / 60 s once it returns."""
    from app.services.market import data_feed

    monkeypatch.setattr(IBConnection, "connected", property(lambda self: True))
    conn = IBConnection()
    conn.data_competing_at, conn.heartbeat_misses = 1.0, 0  # feed lost (not live)
    monkeypatch.setattr(data_feed, "ib_connection", conn)
    monkeypatch.setattr(data_feed, "_last_probe", 1000.0)
    clock = [1000.0 + data_feed.PROBE_LOST_SECONDS + 1]
    monkeypatch.setattr(data_feed.time, "monotonic", lambda: clock[0])
    conn.server_connected = False
    assert not data_feed.probe_due()  # 16 s: the lost feed's pace would probe, the servers are gone
    clock[0] = 1000.0 + data_feed.PROBE_SERVER_DOWN_SECONDS - 1
    assert not data_feed.probe_due()
    clock[0] = 1000.0 + data_feed.PROBE_SERVER_DOWN_SECONDS + 1
    assert data_feed.probe_due()  # still probes, slowly (a missed 1102 can't strand the flag)
    conn.server_connected = True
    clock[0] = 1000.0 + data_feed.PROBE_LOST_SECONDS + 1
    assert data_feed.probe_due()  # link back: the lost feed's 15 s again
    assert data_feed.PROBE_SERVER_DOWN_SECONDS == 300.0


def test_the_quote_fallback_asks_no_history_while_tws_has_lost_ibs_servers(monkeypatch):
    """12-10 00:15-07:35: each of the Quote Recorder's 6 symbols tried the bar-close fallback ~120 times an
    hour, each request timing out (30 s) and its cancel drawing error 366. Without IB's servers it can't
    answer: no request, no close."""
    service = market_mod.MarketService()
    calls = []

    async def history(contract, *args, **kwargs):
        calls.append(contract.symbol)
        return [{"close": 10.0}]

    monkeypatch.setattr(service, "get_contract_history", history)
    monkeypatch.setattr(market_mod.ib_connection, "server_connected", False)
    aaa = SimpleNamespace(symbol="AAA", conId=1)
    assert asyncio.run(service._read_last_bar_close(aaa)) is None and calls == []
    monkeypatch.setattr(market_mod.ib_connection, "server_connected", True)
    assert asyncio.run(service._read_last_bar_close(aaa)) == 10.0 and calls == ["AAA"]
