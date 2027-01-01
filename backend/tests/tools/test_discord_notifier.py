"""The Discord notifier (algo/tools/discord_notifier.py): fills once, alerts, highlights."""

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 30, 10, 5, tzinfo=NY)  # a Monday, RTH


@pytest.fixture
def dn(broker, monkeypatch, tmp_path):
    from tools import discord_notifier as mod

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
    n.executions_dir = str(tmp_path / "executions")  # no saved days: live fills only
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
        "**top_trade_rate** exit SELL 6 SNDK @ 80.50" in fills[0]
        and "realized **-12.36**" in fills[0]
    )
    assert "manual (TWS)" in fills[0] and "e1" not in fills[0]

    # A restart reads the state file: nothing is posted again.
    again = mod.DiscordNotifier(send=n._send)
    again.backend.http = broker.client()
    run(again.poll_fills())
    assert len([1 for ch, _ in n.sent_messages if ch == "fills"]) == 1


def test_alerts_fire_on_change_and_not_every_poll(dn, monkeypatch):
    from tools import discord_notifier as mod

    _, n = dn
    algos = [{"key": "orb", "trades": True, "running": True,
              "protection": {"AVGO": {"shares": 3, "status": "over", "expected": True},
                             "SCHX": {"shares": 72, "status": "none", "expected": False}}}]  # fmt: skip
    health = {
        "ib_connected": True,
        "ib_server_connected": True,
        "market_data": {"live": False, "blocked": []},
    }
    t = {"now": 1000.0}
    monkeypatch.setattr(mod.clock, "monotonic", lambda: t["now"])
    lines = run(n.check_alerts(health, algos))
    assert any("not live" in x for x in lines)
    assert not any("AVGO" in x for x in lines)  # a stop gap waits out its own grace
    t["now"] += mod.PROT_GRACE_SECONDS + 1
    lines = run(n.check_alerts(health, algos))
    assert any("AVGO 3 sh has stops for MORE" in x for x in lines)
    assert not any("SCHX" in x for x in lines)  # no stop by design isn't an alert
    assert (
        run(n.check_alerts(health, algos)) == []
    )  # still open: no repeat before the re-alert time
    # Restart-like outages wait out the grace period before they alert.
    algos[0]["running"] = False
    down = {"ib_connected": False}
    assert not any("stopped" in x or "disconnected" in x for x in run(n.check_alerts(down, algos)))
    t["now"] += mod.GRACE_SECONDS + 1
    lines = run(n.check_alerts(down, algos))
    assert any("orb stopped running" in x for x in lines)
    assert any("disconnected" in x for x in lines)


def test_the_tws_alert_says_why_tws_refused_the_connection():
    from tools import discord_notifier as mod

    err = {"code": 10141, "message": "Paper trading disclaimer must first be accepted",
           "hint": "accept the paper-trading disclaimer in TWS", "at": 1.0}  # fmt: skip
    found = mod.health_alerts({"ib_connected": False, "connect_error": err}, NOW)
    assert found["tws"] == (
        "🔴 TWS / IB Gateway disconnected — IB error 10141: accept the paper-trading disclaimer in TWS"
    )
    no_hint = {"code": None, "message": "ConnectionRefusedError: refused", "hint": None}
    found = mod.health_alerts({"ib_connected": False, "connect_error": no_hint}, NOW)
    assert found["tws"] == "🔴 TWS / IB Gateway disconnected — ConnectionRefusedError: refused"
    # no reason known (an older backend, or none recorded yet): the plain alert, same key
    assert mod.health_alerts({"ib_connected": False}, NOW) == {
        "tws": "🔴 TWS / IB Gateway disconnected"
    }


def test_a_restart_inside_the_grace_period_never_alerts(dn, monkeypatch):
    from tools import discord_notifier as mod

    _, n = dn
    t = {"now": 5000.0}
    monkeypatch.setattr(mod.clock, "monotonic", lambda: t["now"])
    ok = {"ib_connected": True, "ib_server_connected": True, "market_data": {"live": True}}
    algos = [{"key": "orb", "trades": True, "running": True, "protection": {}}]
    assert run(n.check_alerts(ok, algos)) == []
    # backend down, then up again in 20 s; the algo restarted meanwhile
    algos[0]["running"] = False
    assert run(n.check_alerts(None, None)) == []
    t["now"] += 20
    assert run(n.check_alerts(ok, algos)) == []
    algos[0]["running"] = True
    t["now"] += 20
    assert run(n.check_alerts(ok, algos)) == []
    t["now"] += mod.GRACE_SECONDS * 2
    assert run(n.check_alerts(ok, algos)) == [] and n.sent_messages == []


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
        "top_trade_rate: 1 trades -2.02 (fees 2.02)" in text
        and "SCHX +72 (etf_dual_momentum) · no stop by design" in text
    )
    assert "restart to apply settings: top_trade_rate" in text and "DU123" not in text
    assert "TWS shows" not in text  # IB gave no figures


@pytest.mark.parametrize("hour, sold, says", [(16, 90, True), (16, 5, False), (20, 90, False)])
def test_the_highlight_ties_its_total_to_what_tws_shows(dn, broker, monkeypatch, hour, sold, says):
    """Not at 20:00, when IB's figures are the next trading day's, nor just after a fill."""
    module, n = dn
    now = datetime(2026, 12, 23, hour, 0, 5, tzinfo=NY)
    monkeypatch.setattr(module, "now_ny", lambda: now)
    broker.executions = [_fill(1) | {"time": (now - timedelta(seconds=sold)).isoformat()}]
    answers = {
        "/account/pnl": [{"dailyPnL": -140.0, "realizedPnL": -70.0}],
        "/account/profile": [
            {"tag": "NetLiquidation", "value": 1.0, "currency": "CAD"},
            {"tag": "ExchangeRate", "value": 1.4, "currency": "USD"},
        ],
    }
    ask = n.backend.get

    async def get(path, **kwargs):
        return (
            {"success": True, "data": answers[path]}
            if path in answers
            else await ask(path, **kwargs)
        )

    monkeypatch.setattr(n.backend, "get", get)
    text = "\n".join(run(n.highlight(None, [])))
    assert ("TWS shows -140.00 CAD = -100.00 USD: closed trades -50.00" in text) is says
    assert ("mostly open positions, -50.00" in text) is says


def test_chunks_stay_under_discords_limit():
    from tools.discord_notifier import chunks

    parts = chunks(["x" * 1000] * 5)
    assert all(len(p) <= 1900 for p in parts) and sum(p.count("x") for p in parts) == 5000


def test_registered_as_a_non_trading_tool():
    from app.services.algos.algo_service import ALGOS

    entry = next(a for a in ALGOS if a["key"] == "discord_notifier")
    assert entry["trades"] is False and entry["script"] == "tools/discord_notifier.py"


def test_fill_kinds_tell_entries_from_exits():
    from tools.discord_notifier import fill_kinds

    fills = [_fill(1), _fill(2, side="SLD", minutes=5), _fill(3, side="SLD", minutes=6),
             _fill(4, ref="algo:etf_dual_momentum", side="SLD", pnl=4.35, minutes=7)]  # fmt: skip
    assert fill_kinds(fills) == {"e1": "entry", "e2": "exit", "e3": "entry", "e4": "exit"}
    # e3: a new short; e4: a carried-in position, known from IB's realized P&L


def test_a_failing_channel_pauses_and_nothing_is_lost(dn, broker, monkeypatch):
    from tools import discord_notifier as mod

    _, n = dn
    t = {"now": 100.0}
    monkeypatch.setattr(mod.clock, "monotonic", lambda: t["now"])
    calls = []

    async def down(channel, text):
        calls.append(channel)
        return False

    n._send = down
    broker.executions = [_fill(1)]
    run(n.poll_fills())  # first run: history
    broker.executions.append(_fill(2, side="SLD", minutes=5))
    run(n.poll_fills())
    assert "e2" not in n.sent and n.failures["fills"] == 1
    run(n.poll_fills())  # paused: no second try right away
    assert calls == ["fills"]
    run(n.check_alerts({"ib_connected": False}, []))  # seen: inside the grace period
    t["now"] += mod.GRACE_SECONDS + 1
    lines = run(n.check_alerts({"ib_connected": False}, []))
    assert lines == [] and n.pending_alerts  # the alert waits, it isn't dropped

    async def up(channel, text):
        n.sent_messages.append((channel, text))
        return True

    n._send, n.paused_until = up, {}  # Discord is back
    run(n.poll_fills())
    assert "e2" in n.sent
    assert any("disconnected" in x for x in run(n.check_alerts({"ib_connected": False}, [])))


def test_new_log_errors_and_a_quiet_recorder_alert(dn):
    _, n = dn
    health = {"ib_connected": True, "ib_server_connected": True, "market_data": {"live": True}}

    def algos(errors, stale=False):
        return [
            {"key": "gap_continuation", "trades": True, "running": True,
             "last_run": {"file": "gap_1.log", "counts": {"error": errors}, "last_line": "[10:01] ITUB order rejected"}},
            {"key": "book_recorder", "trades": False, "running": True,
             "recording": {"stale": stale, "age_s": 900}},
        ]  # fmt: skip

    assert run(n.check_alerts(health, algos(1))) == []  # the first look is the baseline
    lines = run(n.check_alerts(health, algos(3, stale=True)))
    assert any(
        "gap_continuation: 2 new error line(s)" in x and "ITUB order rejected" in x for x in lines
    )
    assert any("book_recorder has written nothing for 15 min" in x for x in lines)
    assert run(n.check_alerts(health, algos(3, stale=True))) == []  # no repeat


def test_an_algo_failing_every_poll_alerts_once_per_realert_window(dn):
    """12-02 TWS outage: quote_recorder logged 6 503s every 5 s and each poll's count made a new
    alert key, so the 30-min re-alert never applied (2,226 posts 23:30-04:06). One alert per algo
    per window, quiet polls in between included; and none while TWS is down (its 503s)."""
    _, n = dn
    up = {"ib_connected": True, "ib_server_connected": True, "market_data": {"live": True}}

    def algos(errors):
        return [{"key": "quote_recorder", "trades": False, "running": True,
                 "last_run": {"file": "q_1.log", "counts": {"error": errors}, "last_line": "503"}}]  # fmt: skip

    assert run(n.check_alerts(up, algos(0))) == []  # baseline
    first = run(n.check_alerts(up, algos(6)))
    assert sum("quote_recorder" in x for x in first) == 1
    later = []
    for e in (12, 12, 18, 24):  # a quiet poll in between must not reset the throttle
        later += run(n.check_alerts(up, algos(e)))
    assert not any("quote_recorder" in x for x in later)
    n.alerts = {k: v - 31 * 60 for k, v in n.alerts.items()}  # the window passes
    again = run(n.check_alerts(up, algos(30)))
    assert sum("quote_recorder" in x for x in again) == 1

    down = {"ib_connected": False, "ib_server_connected": False, "market_data": {"live": False}}
    n.alerts, n.pending_alerts = {}, {}
    out = []
    for e in (36, 42, 48):
        out += run(n.check_alerts(down, algos(e)))
    assert not any("new error line" in x for x in out)
    assert not any(k.startswith("errors:") for k in n.pending_alerts)  # not merely unsent
    assert any(k == "tws" for k in n.since)  # the outage itself is tracked (posted after its grace)


def test_note_posts_to_claude_updates(monkeypatch):
    from tools import discord_notifier as mod

    monkeypatch.setattr(mod, "webhooks", lambda env_path=None: {"claude": "c"})
    posted = []

    async def fake_post(self, channel, text):
        posted.append((channel, text))
        return True

    monkeypatch.setattr(mod.DiscordNotifier, "_post", fake_post)
    assert run(mod.note("[Deploy] #157 deployed")) and posted == [
        ("claude", "[Deploy] #157 deployed")
    ]


def test_a_stop_gap_from_the_algos_own_exit_never_alerts(dn, monkeypatch):
    """A time-stop close cancels the stop, then sells: a few seconds of "NO stop"."""
    from tools import discord_notifier as mod

    _, n = dn
    t = {"now": 100.0}
    monkeypatch.setattr(mod.clock, "monotonic", lambda: t["now"])
    ok = {"ib_connected": True, "ib_server_connected": True, "market_data": {"live": True}}
    gap = {"NBIS": {"shares": -5, "status": "none", "expected": True}}
    algos = [{"key": "top_trade_rate", "trades": True, "running": True, "protection": gap}]
    assert run(n.check_alerts(ok, algos)) == []
    t["now"] += 5
    assert run(n.check_alerts(ok, algos)) == []
    algos[0]["protection"] = {}  # closed
    t["now"] += 5
    assert run(n.check_alerts(ok, algos)) == [] and n.sent_messages == []
    # a real gap that lasts is still reported
    algos[0]["protection"] = gap
    assert run(n.check_alerts(ok, algos)) == []
    t["now"] += mod.PROT_GRACE_SECONDS + 1
    assert any("NBIS -5 sh has NO stop" in x for x in run(n.check_alerts(ok, algos)))


def test_every_posted_message_is_logged(dn, monkeypatch):
    """11-30: the user got 'no stop' alerts nobody could find afterwards; each post now leaves a run-log line."""
    _, n = dn
    logged = []
    n.say = logged.append
    assert run(n.send("alerts", ["SNDK -10 sh has NO stop"]))
    assert logged == ["posted to alerts: SNDK -10 sh has NO stop"]
    logged.clear()
    assert run(n.send("fills", [f"fill {i}" for i in range(7)]))
    assert logged == ["posted to fills: fill 0 | fill 1 | fill 2 | fill 3 | fill 4 (+2 more)"]


def test_a_failed_post_is_not_logged_as_posted(dn, monkeypatch):
    _, n = dn
    logged = []
    n.say = logged.append

    async def down(channel, text):
        return False

    n._send = down
    assert not run(n.send("alerts", ["x"]))
    assert not any(line.startswith("posted to") for line in logged)


def test_the_note_command_never_opens_a_run_log(monkeypatch):
    """A `note` run that logged would create a run-log file and rewrite the running notifier's pid
    marker (run_logger.write_line); a failed note did that before 12-01."""
    from tools import discord_notifier as mod

    to_run_log = []
    monkeypatch.setattr(mod, "log", to_run_log.append)  # the run-log logger
    monkeypatch.setattr(mod, "webhooks", lambda env_path=None: {"claude": "c"})

    async def refused(self, channel, text):
        return False  # Discord refuses: the failure path logs too

    monkeypatch.setattr(mod.DiscordNotifier, "_post", refused)
    assert run(mod.note("hello")) is False
    assert to_run_log == []


def test_the_notifier_never_alerts_on_its_own_log(dn):
    """12-01 15:55-16:01: an alert about another algo's errors was logged as 'posted to alerts: ...
    error line(s) ...', read back as a new error in the notifier's own log, and alerted on every poll (78
    alerts). Its own log is never a source of error alerts; another algo's still is, with the text shown."""
    _, n = dn
    health = {"ib_connected": True, "ib_server_connected": True, "market_data": {"live": True}}

    def algos(errors):
        return [
            {"key": "discord_notifier", "trades": False, "running": True,
             "last_run": {"file": "dn_1.log", "counts": {"error": errors},
                          "last_line": {"time": "16:00:28", "text": "posted to alerts: 🟠 x: 1 new error line(s)"}}},
            {"key": "top_trade_rate", "trades": True, "running": True,
             "last_run": {"file": "ttr_1.log", "counts": {"error": errors},
                          "last_line": {"time": "15:55:03", "text": "[WMB] session-end flatten failed"}}},
        ]  # fmt: skip

    assert run(n.check_alerts(health, algos(1))) == []  # baseline
    lines = run(n.check_alerts(health, algos(5)))
    assert not any("discord_notifier" in x for x in lines)
    assert any(
        "top_trade_rate: 4 new error line(s)" in x
        and "(last line: [WMB] session-end flatten failed)" in x
        for x in lines
    )


def test_a_pending_fresh_fill_is_not_a_stop_alert(dn):
    """Paper 2026-12-03: top trade rate's ARM short was bought back 33 s after its entry; its
    ledger kept the fresh fill while the account was flat, and /algos/ read "none" until the
    fresh-fill window ended, so #alerts said "ARM -2 sh has NO stop" for a closed trade.
    /algos/ now reports such a symbol as pending."""
    from tools import discord_notifier as mod

    algo = {"key": "top_trade_rate", "trades": True,
            "protection": {"ARM": {"shares": -2, "status": "pending", "expected": True},
                           "NBIS": {"shares": -5, "status": "none", "expected": True}}}  # fmt: skip
    assert list(mod.protection_alerts(algo)) == ["prot:top_trade_rate:NBIS"]


def test_a_tws_too_old_for_include_early_alerts(monkeypatch):
    from tools import discord_notifier as mod

    up = {"ib_connected": True, "ib_server_connected": True}
    text = mod.health_alerts({**up, "server_version": 227}, NOW)["tws_version"]
    assert "227 < 228" in text and "IB_INCLUDE_EARLY=0" in text
    for ok in (228, 229, None):  # current; newer; an older backend without the field
        assert "tws_version" not in mod.health_alerts({**up, "server_version": ok}, NOW), ok
    monkeypatch.setattr(mod, "EARLY_ENABLED", False)  # nothing sends includeEarly
    assert "tws_version" not in mod.health_alerts({**up, "server_version": 227}, NOW)


def test_a_portfolio_gap_alerts_once_it_outlasts_a_fills_lag():
    from tools import discord_notifier as mod

    up = {"ib_connected": True, "ib_server_connected": True}
    gap = {"synced": False, "missing": ["EFA", "KO"], "missing_s": 1.0, "resyncs": 0}
    assert "portfolio" not in mod.health_alerts(
        {**up, "portfolio": gap}, NOW
    )  # a fill's ~0.1 s lag
    gap["missing_s"], gap["resyncs"] = 45.0, 1
    text = mod.health_alerts({**up, "portfolio": gap}, NOW)["portfolio"]
    assert "EFA, KO" in text and "45 s" in text and "503" in text
    ok = {"synced": True, "missing": [], "missing_s": 0.0, "resyncs": 1}
    assert "portfolio" not in mod.health_alerts({**up, "portfolio": ok}, NOW)
    assert "portfolio" not in mod.health_alerts(up, NOW)  # an older backend without the field


def test_an_account_daily_loss_past_the_line_alerts_once_and_clears_with_hysteresis(
    dn, monkeypatch
):
    from tools import discord_notifier as mod

    _, n = dn
    t = {"now": 1000.0}
    monkeypatch.setattr(mod.clock, "monotonic", lambda: t["now"])
    health = {"ib_connected": True, "ib_server_connected": True, "market_data": {"live": True}}

    def pnl(v):
        return [
            {
                "account": "DU0000000",
                "dailyPnL": v,
                "unrealizedPnL": -100.0,
                "realizedPnL": v + 100.0,
            }
        ]

    assert run(n.check_alerts(health, [], pnl(-749.0))) == []  # inside the line
    assert run(n.check_alerts(health, [], pnl(-750.0))) == []  # past it: waits out the grace
    t["now"] += mod.DAILY_LOSS_GRACE_SECONDS
    lines = run(n.check_alerts(health, [], pnl(-750.0)))
    assert len(lines) == 1 and "-750.00" in lines[0] and "realized -650.00" in lines[0]
    assert "DU0000000" not in lines[0]  # never the account number
    assert (
        run(n.check_alerts(health, [], pnl(-900.0))) == []
    )  # still open: no repeat before the re-alert time
    t["now"] += mod.REALERT_MINUTES * 60 + 1
    run(n.check_alerts(health, [], pnl(-900.0)))  # due again: re-posted
    t["now"] += mod.REALERT_MINUTES * 60 + 1
    # above the line but not back under 80% of it: still alerting (a fresh due post, nothing left queued)
    assert run(n.check_alerts(health, [], pnl(-650.0)))
    assert run(n.check_alerts(health, [], pnl(-590.0))) == []  # under 80% of the line: cleared
    assert (
        run(n.check_alerts(health, [], pnl(-749.0))) == []
    )  # cleared: the full line applies again
    assert run(n.check_alerts(health, [], pnl(-760.0))) == []  # a new occurrence: the grace again
    t["now"] += mod.DAILY_LOSS_GRACE_SECONDS
    assert run(n.check_alerts(health, [], pnl(-760.0)))


def test_a_momentary_daily_pnl_dip_at_a_fill_posts_nothing(dn, monkeypatch):
    """12-11: IB's dailyPnL read -2,017.64 one second after a top trade rate fill (realized -556.03,
    unrealized -271.06), then about -600 again; each of the day's 7 daily-loss alerts came within 2 s
    of a fill. A dip shorter than DAILY_LOSS_GRACE_SECONDS posts nothing, and the text queued while
    alerting is dropped once the loss clears (10:31: '-600.03 is past the -750 line' was such a text,
    posted after it had cleared)."""
    from tools import discord_notifier as mod

    _, n = dn
    t = {"now": 1000.0}
    monkeypatch.setattr(mod.clock, "monotonic", lambda: t["now"])
    health = {"ib_connected": True, "ib_server_connected": True, "market_data": {"live": True}}

    def poll(v):
        t["now"] += mod.POLL_SECONDS
        return run(n.check_alerts(health, [], [{"dailyPnL": v, "realizedPnL": -556.03}]))

    assert poll(-2017.64) == [] and poll(-611.78) == [] and poll(-590.0) == []  # the dip: nothing
    while t["now"] < 1000.0 + 2 * mod.DAILY_LOSS_GRACE_SECONDS:
        poll(-800.0)
    alerts = [m for ch, m in n.sent_messages if ch == "alerts"]
    assert len(alerts) == 1 and "-800.00" in alerts[0]  # a lasting loss still alerts, once
    assert poll(-650.0) == []  # still alerting (inside 80% of the line): its text is only queued
    assert poll(-590.0) == []  # cleared
    for _ in range(3):
        assert poll(-500.0) == []  # the queued "-650.00" text is never posted
    assert not any("-650.00" in m for _, m in n.sent_messages)


def test_the_daily_loss_alert_skips_missing_values_and_can_be_off():
    from tools import discord_notifier as mod

    assert mod.pnl_alerts([{"dailyPnL": float("nan")}, {"dailyPnL": None}, {}]) == {}
    assert mod.pnl_alerts(None) == {} and mod.pnl_alerts([{"dailyPnL": -5000.0}], limit=0) == {}
    two = mod.pnl_alerts([{"dailyPnL": -10.0}, {"dailyPnL": -800.0}], limit=750)
    assert (
        list(two) == ["dailyloss:1"] and "realized" not in two["dailyloss:1"]
    )  # no parts when IB sent none


def test_each_poll_reads_the_accounts_daily_pnl(dn, monkeypatch):
    _, n = dn
    real_get = n.backend.get
    seen = {}

    async def get(path, **kw):
        if path == "/account/pnl":
            return {"success": True, "data": [{"dailyPnL": -800.0}]}
        return await real_get(path, **kw)

    async def check_alerts(health, algos, pnl=None):
        seen["pnl"] = pnl
        return []

    monkeypatch.setattr(n.backend, "get", get)
    monkeypatch.setattr(n, "check_alerts", check_alerts)
    run(n.tick())
    assert seen["pnl"] == [{"dailyPnL": -800.0}]


def test_an_alert_that_clears_never_posts_its_queued_repeat(dn, monkeypatch):
    """12-07..12-10: 7 outages each ended with their own alert posted again 1-5 s after the outage
    (backtest outages) was over, e.g. 'Market data not live (tws)' at 23:45:02 and again at 23:46:07,
    the reconnect at 23:46:06: the repeat queued while it lasted went out once its key cleared, read
    as a new outage. A state alert's queued text is dropped when it clears; it alerts again when it
    comes back."""
    from tools import discord_notifier as mod

    _, n = dn
    t = {"now": 1000.0}
    monkeypatch.setattr(mod.clock, "monotonic", lambda: t["now"])

    def poll(missing_s):
        t["now"] += mod.POLL_SECONDS
        pf = (
            {"synced": False, "missing": ["BMY"], "missing_s": missing_s}
            if missing_s
            else {"synced": True}
        )
        h = {"ib_connected": True, "ib_server_connected": True, "portfolio": pf}
        return run(n.check_alerts(h, []))

    first = poll(31.0)
    assert len(first) == 1 and "for 31 s" in first[0]
    assert poll(36.0) == []  # still on: its new text only queued (re-alert time not reached)
    for _ in range(3):
        assert poll(None) == []  # synced again: the queued "36 s" text is never posted
    assert not any("36 s" in m for _, m in n.sent_messages)
    assert any("for 40 s" in x for x in poll(40.0))  # back: a new occurrence alerts at once


def test_queued_error_counts_and_a_stopped_algo_still_post_after_their_key_clears(dn, monkeypatch):
    """The two kinds kept queued (KEEP_QUEUED): an algo's error lines are found only in the poll
    that saw them, so their queued latest count must survive the quiet polls until the re-alert
    time; a stopped algo is told once even if it was restarted before the post went out."""
    from tools import discord_notifier as mod

    _, n = dn
    t = {"now": 1000.0}
    monkeypatch.setattr(mod.clock, "monotonic", lambda: t["now"])
    ok = {"ib_connected": True, "ib_server_connected": True}

    def algo(errors, running=True):
        return {"key": "orb", "trades": True, "running": running,
                "last_run": {"file": "f", "counts": {"error": errors}, "last_line": f"boom {errors}"}}  # fmt: skip

    run(n.check_alerts(ok, [algo(0)]))  # baseline
    assert any("1 new error" in x for x in run(n.check_alerts(ok, [algo(1)])))
    assert run(n.check_alerts(ok, [algo(4)])) == []  # throttled: queued
    assert run(n.check_alerts(ok, [algo(4)])) == []  # quiet poll: its key clears
    t["now"] += mod.REALERT_MINUTES * 60 + 1
    assert any("3 new error" in x and "boom 4" in x for x in run(n.check_alerts(ok, [algo(4)])))

    down = {"ok": True}

    async def send(channel, text):  # Discord refusing posts for a while
        if not down["ok"]:
            return False
        n.sent_messages.append((channel, text))
        return True

    n.send = send
    run(n.check_alerts(ok, [algo(4, running=False)]))  # stopped: inside the grace
    t["now"] += mod.GRACE_SECONDS + 1
    down["ok"] = False
    assert run(n.check_alerts(ok, [algo(4, running=False)])) == []  # due, but the post failed
    down["ok"] = True
    lines = run(n.check_alerts(ok, [algo(4)]))  # restarted before the post went out
    assert any("orb stopped running" in x for x in lines)  # still told once


def _rt(since, opened, abandoned, errors=None, timed_out=0):
    return {"ib_connected": True, "ib_server_connected": True, "market_data": {"live": True},
            "ib_runtime": {"since": since, "errors": errors or {},
                           "requests": {"opened": opened, "abandoned": abandoned,
                                        "timed_out": timed_out, "failed": 0}}}  # fmt: skip


def test_ib_requests_going_unanswered_alert_and_a_normal_hour_does_not(dn, monkeypatch):
    """The hourly ib_runtime records of 12-04 00h (77 of 1,846 abandoned: normal) and 12-10 01h
    (701 of 1,516 abandoned, IB error 366 x399): only the second alerts, naming the error."""
    mod, n = dn
    t = {"now": 1000.0}
    monkeypatch.setattr(mod.clock, "monotonic", lambda: t["now"])
    s = "2026-12-03T23:46:00-05:00"
    assert not any("unanswered" in x for x in run(n.check_alerts(_rt(s, 5000, 100), [])))
    t["now"] += 3500
    assert not any("unanswered" in x for x in run(n.check_alerts(_rt(s, 6846, 177), [])))
    s = "2026-12-09T23:45:19-05:00"
    run(n.check_alerts(_rt(s, 825, 15, {"162": 7}), []))
    t["now"] += 3500
    lines = run(n.check_alerts(_rt(s, 2341, 716, {"162": 19, "366": 399}), []))
    hit = [x for x in lines if "unanswered" in x]
    assert hit and "701 of 1516" in hit[0] and "366 x399" in hit[0]


def test_ib_request_counts_restart_with_a_new_session_and_age_out(dn, monkeypatch):
    mod, n = dn
    t = {"now": 1000.0}
    monkeypatch.setattr(mod.clock, "monotonic", lambda: t["now"])
    run(n.check_alerts(_rt("a", 1000, 900), []))
    t["now"] += 60
    # a new IB session's counts start at 0: never a negative or a carried-over delta
    assert not any("unanswered" in x for x in run(n.check_alerts(_rt("b", 300, 250), [])))
    t["now"] += 60
    lines = run(n.check_alerts(_rt("b", 600, 500), []))
    assert any("250 of 300" in x for x in lines)  # timed_out counts too: see the next case
    # an hour later the burst has aged out: the alert clears
    t["now"] += mod.IB_REQUESTS_WINDOW_SECONDS + 1
    run(n.check_alerts(_rt("b", 700, 501), []))
    assert "ib_requests" not in n.since
    assert mod.request_alerts([(0, "c", 0, 300, {}), (60, "c", 210, 300, {})])  # timed out / failed
    assert not mod.request_alerts([(0, "c", 0, 0, {}), (60, "c", 199, 200, {})])  # under 200
    assert not mod.request_alerts([(0, "c", 0, 0, {}), (60, "c", 300, 2000, {})])  # under a quarter


def test_an_unanswered_open_order_list_alerts():
    from tools import discord_notifier as mod

    up = {"ib_connected": True, "ib_server_connected": True}
    silent = {"open_orders": {"unanswered_s": 600}}
    assert "10 min" in mod.health_alerts(up | silent, NOW)["open_orders"]
    assert "open_orders" not in mod.health_alerts(up | {"open_orders": {"unanswered_s": 60}}, NOW)
    assert "open_orders" not in mod.health_alerts(up | {"open_orders": {"unanswered_s": None}}, NOW)
    # cut off from IB's servers already has its own alert
    assert "open_orders" not in mod.health_alerts(up | silent | {"ib_server_connected": False}, NOW)
