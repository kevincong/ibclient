"""The Discord notifier (algo/utils/discord_notifier.py): fills once, alerts, highlights."""

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 30, 10, 5, tzinfo=NY)  # a Monday, RTH


@pytest.fixture
def dn(broker, monkeypatch, tmp_path):
    from utils import discord_notifier as mod

    monkeypatch.setattr(mod, "now_ny", lambda: NOW)
    monkeypatch.setattr(
        mod, "webhooks", lambda env_path=None: {"fills": "f", "highlights": "h", "alerts": "a"}
    )
    sent = []

    async def send(channel, text):
        sent.append((channel, text))
        return True

    n = mod.DiscordNotifier(send=send)
    n.backend.http = broker.client()
    n.sent_messages = sent
    return mod, n


def _fill(i, ref="algo:top_trade_rate", side="BOT", pnl=0.0, minutes=0):
    t = (NOW - timedelta(minutes=30 - minutes)).astimezone(ZoneInfo("UTC")).isoformat()
    return {"execId": f"e{i}", "symbol": "SNDK", "side": side, "shares": 6, "price": 80.5,
            "commission": 1.01, "time": t, "orderRef": ref, "realizedPNL": pnl, "secType": "STK"}  # fmt: skip


def run(coro):
    return asyncio.run(coro)


def test_each_fill_is_posted_once_and_the_first_run_skips_history(dn, broker):
    mod, n = dn
    broker.executions = [_fill(1)]
    run(n.poll_fills())
    assert n.sent_messages == []  # first run: earlier fills are history
    broker.executions += [
        _fill(2, side="SLD", pnl=-12.36, minutes=5),
        _fill(3, ref=None, minutes=6),
    ]
    run(n.poll_fills())
    run(n.poll_fills())
    fills = [t for ch, t in n.sent_messages if ch == "fills"]
    assert len(fills) == 1  # one batch, never repeated
    assert (
        "**top_trade_rate** SELL 6 SNDK @ 80.50" in fills[0] and "realized **-12.36**" in fills[0]
    )
    assert "manual (TWS)" in fills[0] and "e1" not in fills[0]

    # A restart reads the state file: nothing is posted again.
    again = mod.DiscordNotifier(send=n._send)
    again.backend.http = broker.client()
    run(again.poll_fills())
    assert len([1 for ch, _ in n.sent_messages if ch == "fills"]) == 1


def test_alerts_fire_on_change_and_not_every_poll(dn):
    _, n = dn
    algos = [{"key": "orb", "trades": True, "running": True,
              "protection": {"AVGO": {"shares": 3, "status": "over", "expected": True},
                             "SCHX": {"shares": 72, "status": "none", "expected": False}}}]  # fmt: skip
    health = {
        "ib_connected": True,
        "ib_server_connected": True,
        "market_data": {"live": False, "blocked": []},
    }
    lines = run(n.check_alerts(health, algos))
    assert any("AVGO 3 sh has stops for MORE" in x for x in lines) and any(
        "not live" in x for x in lines
    )
    assert not any("SCHX" in x for x in lines)  # no stop by design isn't an alert
    assert (
        run(n.check_alerts(health, algos)) == []
    )  # still open: no repeat before the re-alert time
    algos[0]["running"] = False
    assert any("orb stopped running" in x for x in run(n.check_alerts(health, algos)))
    assert any("disconnected" in x for x in run(n.check_alerts({"ib_connected": False}, algos)))


def test_hourly_highlight_reports_pnl_positions_and_stops(dn, broker):
    _, n = dn
    broker.executions = [_fill(1), _fill(2, side="SLD", pnl=-12.36, minutes=5)]
    broker.positions = {"SCHX": {"symbol": "SCHX", "position": 72, "marketPrice": 25.0}}
    algos = [{"key": "etf_dual_momentum", "trades": True, "running": True, "owned": {"SCHX": 72},
              "protection": {"SCHX": {"shares": 72, "status": "none", "expected": False}}, "run_env_stale": {}},
             {"key": "top_trade_rate", "trades": True, "running": True, "owned": {}, "protection": {},
              "run_env_stale": {"TTR_EXCLUDE": {}}}]  # fmt: skip
    health = {
        "mode": "paper_trading",
        "ib_connected": True,
        "market_data": {"live": True},
        "accounts": ["DU123"],
    }
    assert n._highlight_due() == "2026-11-30 10"
    lines = run(n.highlight(health, algos))
    text = "\n".join(lines)
    assert (
        "top_trade_rate: -12.36 (2 fills)" in text
        and "SCHX +72 (etf_dual_momentum) · no stop by design" in text
    )
    assert "restart to apply settings: top_trade_rate" in text and "DU123" not in text


def test_chunks_stay_under_discords_limit():
    from utils.discord_notifier import chunks

    parts = chunks(["x" * 1000] * 5)
    assert all(len(p) <= 1900 for p in parts) and sum(p.count("x") for p in parts) == 5000


def test_registered_as_a_non_trading_tool():
    from app.services.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "discord_notifier")
    assert entry["trades"] is False and entry["script"] == "utils/discord_notifier.py"
