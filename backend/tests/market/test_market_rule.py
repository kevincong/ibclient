"""An option's price increments (IB market rule) when IB is slow to send them.

ib_async gives ``reqMarketRuleAsync`` a fixed 1 s and answers None when it passes. The
fallback ladder is used for that order only: cached, it would price every later order of
that rule on $0.05 / $0.10 ticks until the backend restarts, also penny-tick options.
Driven through ib_async's real request; only the socket is stubbed."""

import asyncio
import logging
from types import SimpleNamespace

from ib_async import IB, Option, PriceIncrement

from app.core.ib import contracts as contracts_mod
from app.core.ib.ib_connection import ib_connection
from app.core.orders.price_ticks import OPTION_FALLBACK_INCREMENTS
from app.services.market.option_service import option_service

OPT = Option("SPY", "20270115", 600.0, "C", "SMART", conId=901)
PENNY = [PriceIncrement(0.0, 0.01)]


def test_a_rule_ib_is_slow_to_send_is_asked_again_not_cached(monkeypatch, caplog):
    ib = IB()
    ib.isConnected = ib.client.isConnected = lambda: True
    asked = []
    ib.client.reqMarketRule = lambda rule: asked.append(rule)  # TWS answers nothing
    monkeypatch.setattr(ib_connection, "get_ib", lambda: ib)
    monkeypatch.setattr(contracts_mod.contracts, "option_market_rule", lambda c: 110)
    monkeypatch.setattr(option_service, "_rule_cache", {})

    async def run():
        with caplog.at_level(logging.WARNING):
            first = await option_service._increments(OPT)  # times out after ib_async's 1 s
        assert first == list(OPTION_FALLBACK_INCREMENTS)
        assert 110 not in option_service._rule_cache, "cached the fallback"

        async def answer(rule):
            return PENNY

        monkeypatch.setattr(ib, "reqMarketRuleAsync", answer)
        assert await option_service._increments(OPT) == [(0.0, 0.01)]
        assert option_service._rule_cache[110] == [(0.0, 0.01)]

    asyncio.run(run())
    assert asked == [110]
    assert any("Market rule 110 unavailable" in r.getMessage() for r in caplog.records)


def test_a_known_rule_is_served_from_the_cache(monkeypatch):
    calls = []

    async def answer(rule):
        calls.append(rule)
        return PENNY

    monkeypatch.setattr(ib_connection, "get_ib", lambda: SimpleNamespace(reqMarketRuleAsync=answer))
    monkeypatch.setattr(contracts_mod.contracts, "option_market_rule", lambda c: 7)
    monkeypatch.setattr(option_service, "_rule_cache", {})

    async def run():
        for _ in range(3):
            assert await option_service._increments(OPT) == [(0.0, 0.01)]

    asyncio.run(run())
    assert calls == [7]
