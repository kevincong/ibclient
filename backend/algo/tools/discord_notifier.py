"""Discord notifier — fills, hourly highlights and alerts for the phone.

It places no orders. It reads the backend (``/orders/executions``,
``/health``, ``/algos/``, ``/positions/``) and posts to the user's private
Discord server through incoming webhooks, one per channel, from the repo-root
``.env`` (git-ignored; never logged):

- ``DISCORD_WEBHOOK_FILLS``: every new fill (time, algo, entry / exit, side,
  shares, symbol, price, order type when the backend still knows the order,
  commission; IB's realized P&L on a closing fill), batched per poll so a
  bracket entry is one message. Each fill is posted once: the
  execIds already sent are kept in ``logs/discord_notifier.state.json``.
- ``DISCORD_WEBHOOK_HIGHLIGHTS``: once an hour (DN_HIGHLIGHT_HOURS, default
  04-20 New York time) on trading days: health, today's closed trades and net
  per algo the scorecard's way (``backtest.performance.scorecard.build`` on the saved and
  live fills: matched by algo tag, test fills in ``excluded.json`` left out),
  open positions with their owner and stop status, the hour's
  fill count, and anything that needs the user.
- ``DISCORD_WEBHOOK_ALERTS``: at once, and again every DN_REALERT_MINUTES
  while it lasts: TWS / IB server disconnected (with why TWS refused the backend and what to
  do, from /health ``connect_error``, e.g. 10141: accept the paper-trading disclaimer), market
  data not live during a
  session, an owned position whose stops cover it not exactly once for DN_PROT_GRACE_SECONDS
  (20; where a stop is expected: an algo's own exit leaves seconds without one), an algo that
  stopped running, new error lines in an algo's log (once per algo per DN_REALERT_MINUTES, not
  while TWS is down), IB requests going unanswered (/health ``ib_runtime``: abandoned + timed
  out + failed over the last hour at or above DN_IB_REQUESTS_ALERT and a quarter of the requests
  sent, with the IB error codes that grew most).

- ``DISCORD_WEBHOOK_CLAUDE``: never posted by the loop. ``note`` posts one
  status note there (the research loop's updates):
  ``python backend/algo/tools/discord_notifier.py note "text"``.

A channel without a webhook is skipped. The account number is never posted.

Run (backend must be up):
    python backend/algo/tools/discord_notifier.py
"""

import asyncio
import json
import math
import os
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# isort: split
import httpx
from dotenv import dotenv_values

from utils import BackendClient, algo_key, clock, make_logger, now_ny, run_algo, run_logger
from utils import session as market_session

# isort: split
from backtest.performance import scorecard

from app.core.market_calendar import NY, is_trading_day
from app.core.orders.routing import EARLY_ENABLED, EARLY_SESSION_SERVER_VERSION

ENV_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    ".env",
)
CHANNELS = ("fills", "highlights", "alerts", "claude")
POLL_SECONDS = float(os.environ.get("DN_POLL_SECONDS", "5"))
HIGHLIGHT_HOURS = range(*[int(x) for x in os.environ.get("DN_HIGHLIGHT_HOURS", "4,21").split(",")])
REALERT_MINUTES = float(os.environ.get("DN_REALERT_MINUTES", "30"))
# A restart or redeploy takes the backend, TWS's link or an algo's process down
# for seconds: these alerts wait until the condition has lasted this long.
GRACE_SECONDS = float(os.environ.get("DN_GRACE_SECONDS", "180"))
GRACE_KEYS = ("backend", "tws", "ib_server", "stopped:")
# An algo's own exits leave a position without a stop for a few seconds: a time-stop
# close cancels the stop and then sells, and after a stop fills the account's position
# takes seconds to reach 0 (top trade rate 2026-11-30: alerts on positions that were
# being closed). A stop alert waits until the gap has lasted this long.
PROT_GRACE_SECONDS = float(os.environ.get("DN_PROT_GRACE_SECONDS", "20"))
# Alerts whose queued text survives its key clearing: an algo's new error lines (the latest count) and
# a stopped algo (told once, even if it is restarted before the post). Every other alert is a state:
# once it clears, its queued repeat is dropped.
KEEP_QUEUED = ("errors:", "stopped:")
LIMIT = 1900  # Discord allows 2000 characters per message
# Account daily P&L (IB's dailyPnL, base currency: the day's change, i.e. today's realized plus the open positions'
# move since the prior close; not realized + their unrealized since entry) at or below minus this alerts; 0 = off.
# Alert only: nothing is stopped. 750 = worse than every saved paper day so far (scorecard nets 11-24..12-08:
# +30 to -730, typically -150..-370). Once alerting, it stays until the loss is back under 80% of the line, so a
# P&L hovering at the line doesn't alert on every crossing.
DAILY_LOSS_ALERT = float(os.environ.get("DN_DAILY_LOSS_ALERT", "750"))
DAILY_LOSS_CLEAR = 0.8
# IB's dailyPnL dips for a moment at a fill: 12-11 each of the 7 daily-loss alerts came within 2 s of an algo
# fill and read -832..-2,502 while realized and unrealized barely moved; twice it read about -600 5-40 s later.
# The alert waits until the loss has lasted this long (polls every DN_POLL_SECONDS).
DAILY_LOSS_GRACE_SECONDS = float(os.environ.get("DN_DAILY_LOSS_GRACE_SECONDS", "30"))

# IB requests that ended unanswered (ib_async's abandoned + timed_out + failed, /health ib_runtime) over the
# last hour at or above this, and at least IB_REQUESTS_SHARE of the requests sent, alert; 0 = off. 12-02..12-13
# hourly records (backtest/data/ib_events): outside two incidents at most 169 an hour (8% of those sent); 12-10
# 01-08h ~740 of ~1,750 an hour (IB error 366 ~500 an hour), 12-12 12-16h 231-1,902 of 241-1,914.
IB_REQUESTS_ALERT = int(os.environ.get("DN_IB_REQUESTS_ALERT", "200"))
IB_REQUESTS_SHARE = 0.25
IB_REQUESTS_WINDOW_SECONDS = 3600.0

log = make_logger("discord_notifier")


def webhooks(env_path: str = ENV_PATH) -> dict[str, str]:
    """channel -> webhook URL, from the environment or .env (env wins)."""
    file = dotenv_values(env_path) if os.path.exists(env_path) else {}
    out = {}
    for ch in CHANNELS:
        name = f"DISCORD_WEBHOOK_{ch.upper()}"
        url = os.environ.get(name) or file.get(name)
        if url:
            out[ch] = url
    return out


def chunks(lines: list[str], limit: int = LIMIT) -> list[str]:
    """Join lines into messages under Discord's size limit."""
    out, cur = [], ""
    for line in lines:
        line = line[:limit]
        if cur and len(cur) + 1 + len(line) > limit:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out


def _algo(ref: str | None) -> str:
    ref = ref or ""
    return algo_key(ref) or ref or "manual (TWS)"


def fill_kinds(execs: list[dict]) -> dict[str, str]:
    """execId -> "entry" / "exit": a fill that shrinks the algo's position in
    the symbol (today's fills in time order) or carries IB realized P&L is an
    exit. A position carried in from an earlier day is known only from IB's
    realized P&L on its closing fill."""
    net: dict[tuple, float] = {}
    out = {}
    for e in sorted(execs, key=lambda e: (e.get("time") or "", e.get("execId") or "")):
        key = (e.get("orderRef") or "", e.get("symbol"))
        sign = 1 if str(e.get("side", "")).upper() in ("BOT", "BUY") else -1
        before = net.get(key, 0.0)
        closing = (before * sign < 0) or bool(e.get("realizedPNL"))
        out[e.get("execId")] = "exit" if closing else "entry"
        net[key] = before + sign * float(e.get("shares") or 0)
    return out


def format_fill(e: dict, kind: str | None = None, order_type: str | None = None) -> str:
    """One fill on one line (New York time)."""
    t = datetime.fromisoformat(e["time"]).astimezone(NY).strftime("%H:%M:%S")
    side = "BUY" if str(e.get("side", "")).upper() in ("BOT", "BUY") else "SELL"
    shares = float(e.get("shares") or 0)
    what = " ".join(x for x in (kind, side) if x)
    line = f"`{t}` **{_algo(e.get('orderRef'))}** {what} {shares:g} {e['symbol']} @ {float(e['price']):.2f}"
    if order_type:
        line += f" ({order_type})"
    fee = e.get("commission")
    line += f" · fee {fee:.2f}" if fee is not None else " · fee pending"
    pnl = e.get("realizedPNL")
    if pnl:
        line += f" · realized **{pnl:+.2f}**"
    return line


_COVERAGE = {
    "none": "has NO stop",
    "over": "has stops for MORE than its shares",
    "under": "is only partly covered by stops",
}


OPEN_ORDERS_ALERT_S = 120  # s: TWS hangs a request or two now and then
PORTFOLIO_ALERT_S = 30  # s: a fill's position event leads its portfolio row by ~0.1 s


def health_alerts(health: dict | None, now: datetime) -> dict[str, str]:
    """Alert key -> text for the backend / TWS / IB server / market data."""
    if health is None:
        return {"backend": "🔴 Backend not answering /health"}
    found = {}
    if not health.get("ib_connected"):
        found["tws"] = "🔴 TWS / IB Gateway disconnected"
        err = health.get("connect_error")  # why TWS refused the last attempt (#211)
        if err:
            code = err.get("code")
            what = err.get("hint") or err.get("message") or ""
            # no IB code (a refused socket, a timeout): no "IB error ?" before the reason
            found["tws"] += f" — IB error {code}: {what}" if code is not None else f" — {what}"
    elif health.get("ib_server_connected") is False:
        found["ib_server"] = "🔴 TWS cut off from IB's servers"
    version = health.get("server_version")
    if EARLY_ENABLED and version is not None and version < EARLY_SESSION_SERVER_VERSION:
        # ib_async refuses an includeEarly order before sending it on TWS < 10.53 (#354)
        found["tws_version"] = (
            f"🔴 TWS API server version {version} < {EARLY_SESSION_SERVER_VERSION} (TWS 10.53): "
            "overnight orders placed 20:00-21:00 ET will fail; update TWS, or set IB_INCLUDE_EARLY=0 "
            "and restart the backend and the algos"
        )
    silent = (health.get("open_orders") or {}).get("unanswered_s") or 0
    if silent >= OPEN_ORDERS_ALERT_S and "tws" not in found and "ib_server" not in found:
        found["open_orders"] = (
            f"🔴 TWS hasn't answered its open-order list for {silent / 60:.0f} min: closing a position is "
            "refused (cancel-all, close-all and broker stops still work)"
        )
    pf = health.get("portfolio") or {}
    if pf.get("synced") is False and (pf.get("missing_s") or 0) >= PORTFOLIO_ALERT_S:
        found["portfolio"] = (
            f"🔴 Portfolio missing held {', '.join(pf.get('missing') or [])} for "
            f"{pf.get('missing_s'):.0f} s: /positions answers 503, algos keep their last snapshot "
            f"({pf.get('resyncs', 0)} re-request(s); a backend restart opens a fresh session)"
        )
    loss = health.get("day_loss") or {}
    if loss.get("hit_at"):
        what = (
            "nothing new is opened until the next trading day; closes and stops work"
            if loss.get("blocks")
            else "paper account: a warning only"
        )
        found["day_loss"] = (
            f"🔴 The account passed its day loss limit of {loss.get('limit_pct'):g}% at "
            f"{loss['hit_at'][11:16]}: {what}"
        )
    feed = health.get("news_feed") or {}
    for source, seconds in (feed.get("down") or {}).items():
        why = (feed.get(source.lower()) or {}).get("error") or "no answer"
        found[f"news_{source.lower()}"] = (
            f"🟠 News feed: {source} not read for {seconds / 60:.0f} min ({why})"
        )
    md = health.get("market_data") or {}
    if md.get("live") is False and market_session(now) != "CLOSED":
        blocked = ", ".join(md.get("blocked") or []) or "competing login?"
        found["data"] = f"🟠 Market data not live ({blocked}): algos pause entries"
    return found


def runtime_sample(health: dict | None, at: float) -> tuple | None:
    """(time, IB session start, unanswered, sent, error counts) from /health ib_runtime; None without one."""
    rt = (health or {}).get("ib_runtime")
    if not isinstance(rt, dict) or not isinstance(rt.get("requests"), dict):
        return None
    req = rt["requests"]
    bad = sum(int(req.get(k) or 0) for k in ("abandoned", "timed_out", "failed"))
    return at, rt.get("since"), bad, int(req.get("opened") or 0), dict(rt.get("errors") or {})


def request_alerts(samples: list[tuple]) -> dict[str, str]:
    """Alert when IB requests went unanswered between the first and the last sample (one IB session,
    oldest first): at least IB_REQUESTS_ALERT of them and IB_REQUESTS_SHARE of those sent."""
    if not IB_REQUESTS_ALERT or len(samples) < 2:
        return {}
    t0, _, bad0, sent0, err0 = samples[0]
    t1, _, bad1, sent1, err1 = samples[-1]
    bad, sent = bad1 - bad0, sent1 - sent0
    if bad < IB_REQUESTS_ALERT or bad < IB_REQUESTS_SHARE * max(sent, 1):
        return {}
    grew = {c: n - int(err0.get(c) or 0) for c, n in err1.items() if n - int(err0.get(c) or 0) > 0}
    codes = ", ".join(f"{c} x{n}" for c, n in sorted(grew.items(), key=lambda x: -x[1])[:3])
    return {
        "ib_requests": f"🟠 IB requests going unanswered: {bad} of {sent} in the last "
        f"{max(1, round((t1 - t0) / 60))} min (abandoned / timed out / failed)"
        + (f"; IB errors {codes}" if codes else "")
    }


def pnl_alerts(
    rows: list[dict] | None, limit: float = DAILY_LOSS_ALERT, active: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Alert key -> text for an account whose daily P&L (GET /account/pnl) is at or below
    ``-limit``; a key in ``active`` (alerting already) stays until the loss is back under
    ``DAILY_LOSS_CLEAR`` of the line. Keyed by row, never by account number."""
    if not limit or not rows:
        return {}
    found = {}
    for i, r in enumerate(rows):
        v = r.get("dailyPnL")
        if not isinstance(v, (int, float)) or not math.isfinite(v):
            continue  # IB sends nothing (NaN) until it has the day's first value
        key = f"dailyloss:{i}"
        line = -limit * (DAILY_LOSS_CLEAR if key in active else 1.0)
        if v <= line:
            parts = [
                f"{name} {r[k]:+,.2f}"
                for name, k in (
                    ("realized", "realizedPnL"),
                    ("open positions' unrealized", "unrealizedPnL"),
                )
                if isinstance(r.get(k), (int, float)) and math.isfinite(r[k])
            ]
            found[key] = (
                f"🟠 Account daily P&L {v:+,.2f}"
                + (f" ({', '.join(parts)})" if parts else "")
                + f" is past the -{limit:,.0f} alert line (DN_DAILY_LOSS_ALERT): alert only, nothing is stopped"
            )
    return found


def protection_alerts(algo: dict) -> dict[str, str]:
    """A trading algo's owned positions whose stops don't cover them exactly
    once, where a stop is expected (``protection`` from GET /algos/)."""
    if not algo.get("trades", True):
        return {}
    return {
        f"prot:{algo['key']}:{sym}": (
            f"🔴 {algo['key']}: {sym} {p.get('shares', 0):g} sh {_COVERAGE[p['status']]}"
        )
        for sym, p in (algo.get("protection") or {}).items()
        if p.get("expected") and p.get("status") in _COVERAGE
    }


SELF_KEY = "discord_notifier"  # this tool's registry key
POSTED_LOG_LINES = 5  # lines of each posted message copied into the run log


class DiscordNotifier:
    def __init__(
        self,
        send: Callable[[str, str], Awaitable[bool]] | None = None,
        say: Callable[[str], None] | None = None,
    ) -> None:
        # Where this instance's messages go: the run log for the running notifier; `print` for the
        # one-shot `note` command, which must not open a run log (that also rewrites the running
        # notifier's pid marker, so the dashboard would lose it).
        self.say = say or log
        self.backend = BackendClient(log=self.say)
        self.hooks = webhooks()
        self._send = send or self._post
        self._http = httpx.AsyncClient(timeout=20)
        self.state_path = os.path.join(run_logger.LOG_DIR, "discord_notifier.state.json")
        self.executions_dir = scorecard.EXECUTIONS_DIR
        self.sent: set[str] = set()
        self.alerts: dict[str, float] = {}  # alert key -> last posted (monotonic)
        self.was_running: set[str] = set()
        self.since: dict[str, float] = {}  # alert key -> when it was first seen (monotonic)
        self.hour_posted: str | None = None
        self.fills_this_hour = 0
        self.last_highlight_ok = False
        self.order_types: dict = {}  # orderId -> orderType (None: the backend doesn't know it)
        self.failures: dict[str, int] = {}  # channel -> posts failed in a row
        self.paused_until: dict[str, float] = {}  # channel -> monotonic time of the next try
        self.errors_seen: dict[str, tuple] = {}
        self.runtime: list[tuple] = []  # runtime_sample()s of the last hour, one IB session
        self.pending_alerts: dict[
            str, str
        ] = {}  # alert key -> text not posted yet  # algo -> (run log file, error count)
        self._load()

    # --- state ---
    def _load(self) -> None:
        try:
            with open(self.state_path) as f:
                data = json.load(f)
            self.sent = set(data.get("sent", []))
            self.hour_posted = data.get("hour_posted")
        except FileNotFoundError, ValueError:
            pass

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        run_logger.write_atomic(
            self.state_path,
            json.dumps({"sent": sorted(self.sent)[-5000:], "hour_posted": self.hour_posted}),
        )

    # --- sending ---
    async def _post(self, channel: str, text: str) -> bool:
        url = self.hooks.get(channel)
        if not url:
            return False
        body = {"content": text, "username": "ibclient", "allowed_mentions": {"parse": []}}
        for _ in range(4):
            try:
                r = await self._http.post(url, json=body)
                if r.status_code == 429:
                    await asyncio.sleep(float(r.json().get("retry_after", 2)) + 0.25)
                    continue
                if r.status_code < 300:
                    return True
                self.say(f"{channel}: Discord answered {r.status_code}")
                return False
            # ValueError: a 429 from Discord's front door carries a web page, not JSON
            except (httpx.HTTPError, ValueError) as e:
                self.say(f"{channel}: post failed ({type(e).__name__})")
                await asyncio.sleep(2)
        return False

    async def send(self, channel: str, lines: list[str]) -> bool:
        """Post ``lines`` (chunked); False if any part failed. After a failure
        the channel pauses, doubling from 10 s to 5 min, so a dead webhook or a
        Discord outage isn't retried every poll; callers keep what didn't go
        (fills stay unsent, an hourly highlight stays due)."""
        now = clock.monotonic()
        if now < self.paused_until.get(channel, 0.0):
            return False
        ok = True
        for msg in chunks(lines):
            if not await self._send(channel, msg):
                ok = False
                break  # keep the order: the rest goes with the next try
            await asyncio.sleep(0)  # yield between messages
        if ok:
            self.failures[channel] = 0
            # what was posted, so an alert the user saw can be found in the run log
            shown = " | ".join(line[:120] for line in lines[:POSTED_LOG_LINES])
            more = (
                f" (+{len(lines) - POSTED_LOG_LINES} more)" if len(lines) > POSTED_LOG_LINES else ""
            )
            self.say(f"posted to {channel}: {shown}{more}")
        else:
            n = self.failures.get(channel, 0) + 1
            self.failures[channel] = n
            self.paused_until[channel] = now + min(300.0, 10.0 * 2 ** (n - 1))
            self.say(
                f"{channel}: post failed ({n} in a row); retrying in {self.paused_until[channel] - now:.0f} s"
            )
        return ok

    async def close(self) -> None:
        await self.backend.aclose()
        await self._http.aclose()

    async def flatten_owned(self) -> None:
        """Nothing to close: the notifier never trades."""

    # --- fills ---
    async def poll_fills(self) -> None:
        execs = await self.backend.executions()
        if execs is None:
            return
        new = [e for e in execs if e.get("execId") and e["execId"] not in self.sent]
        if not new:
            return
        if not self.sent and not os.path.exists(self.state_path):
            # First run: today's earlier fills are history, not news.
            self.sent = {e["execId"] for e in execs if e.get("execId")}
            self._save()
            log(f"first run: {len(self.sent)} earlier fills marked as seen")
            return
        new.sort(key=lambda e: (e.get("time") or "", e["execId"]))
        kinds = fill_kinds(execs)
        lines = [
            format_fill(e, kinds.get(e["execId"]), await self._order_type(e.get("orderId")))
            for e in new
        ]
        if await self.send("fills", lines) or "fills" not in self.hooks:
            self.sent.update(e["execId"] for e in new)
            self.fills_this_hour += len(new)
            self._save()

    async def _order_type(self, order_id) -> str | None:
        """LMT / STP / TRAIL / MKT ... from /orders/{id}; the backend knows only
        orders it placed since it started, so older ones have none."""
        if order_id is None:
            return None
        if order_id not in self.order_types:
            data = await self.backend.get(f"/orders/{order_id}", quiet=True)
            info = (data.get("data") or {}) if data and data.get("success") else {}
            self.order_types[order_id] = info.get("orderType")
        return self.order_types[order_id]

    # --- alerts ---
    def _due(self, key: str) -> bool:
        last = self.alerts.get(key)
        return last is None or clock.monotonic() - last >= REALERT_MINUTES * 60

    async def check_alerts(
        self, health: dict | None, algos: list[dict] | None, pnl: list[dict] | None = None
    ) -> list[str]:
        """Post the alerts that are new, or due again; returns what was posted."""
        found = health_alerts(health, now_ny())
        found |= self._request_alerts(health)
        found |= pnl_alerts(pnl, active=frozenset(self.since))
        for a in algos or []:
            found |= protection_alerts(a)
        # new log errors while the backend or TWS is down are its 503s: the health alert covers them
        ib_up = bool(health and health.get("ib_connected"))
        changes = self._change_alerts(algos)
        found |= {k: t for k, t in changes.items() if ib_up or not k.startswith("errors:")}
        for key in list(self.alerts):
            # an algo's errors stay throttled through quiet polls: an algo failing every few seconds
            # (12-02 TWS outage: quote_recorder's 503s) alerted on every poll: 2,226 posts 23:30-04:06
            if key not in found and not key.startswith("errors:"):
                del self.alerts[key]  # cleared: a new occurrence alerts at once
        now = clock.monotonic()
        for key in list(self.since):
            if key not in found:
                del self.since[key]
                if not key.startswith(KEEP_QUEUED):
                    # the condition is over: its queued repeat would announce it as it ends (12-07..12-10:
                    # 7 outages' alerts re-posted 1-5 s after the outage ended; 12-11 10:31 "-600.03 is
                    # past the -750 line" after the loss cleared)
                    self.pending_alerts.pop(key, None)
        for key, text in found.items():
            first = self.since.setdefault(key, now)
            if key.startswith(GRACE_KEYS) and now - first < GRACE_SECONDS:
                continue  # probably a restart: wait and see
            if key.startswith("prot:") and now - first < PROT_GRACE_SECONDS:
                continue  # probably the algo's own exit in progress
            if key.startswith("dailyloss:") and now - first < DAILY_LOSS_GRACE_SECONDS:
                continue  # probably IB's momentary dip at a fill
            if key.startswith("errors:"):
                self.pending_alerts[key] = text  # the latest count and line
            else:
                self.pending_alerts.setdefault(key, text)  # until posted (a one-shot one too)
        due = {k: t for k, t in self.pending_alerts.items() if self._due(k)}
        if due and await self.send("alerts", list(due.values())):
            for key in due:
                self.alerts[key] = clock.monotonic()
                self.pending_alerts.pop(key, None)
                if key.startswith("stopped:"):
                    self.was_running.discard(key.split(":", 1)[1])  # told once
            return list(due.values())
        return []

    def _request_alerts(self, health: dict | None) -> dict[str, str]:
        """request_alerts over the last hour's /health samples of the current IB session."""
        sample = runtime_sample(health, clock.monotonic())
        if sample is None:
            return {}
        if self.runtime and self.runtime[-1][1] != sample[1]:
            self.runtime = []  # a new IB session: its counts start again
        self.runtime.append(sample)
        cutoff = sample[0] - IB_REQUESTS_WINDOW_SECONDS
        self.runtime = [s for s in self.runtime if s[0] >= cutoff]
        return request_alerts(self.runtime)

    def _change_alerts(self, algos: list[dict] | None) -> dict[str, str]:
        """Alerts that compare with the previous poll: new error lines in an
        algo's run log, a recorder gone quiet, a trading algo that stopped."""
        found: dict[str, str] = {}
        running = set()
        for a in algos or []:
            run = a.get("last_run") or {}
            errors = (run.get("counts") or {}).get("error") or 0
            seen = self.errors_seen.get(a["key"])
            # never on its own log: its lines quote the alerts it posts (12-01 15:55: an alert about
            # errors, logged as posted, read back as a new error -> an alert every poll)
            if (
                a["key"] != SELF_KEY
                and seen is not None
                and seen[0] == run.get("file")
                and errors > seen[1]
            ):
                last = run.get("last_line") or ""
                last = last.get("text", "") if isinstance(last, dict) else str(last)
                found[f"errors:{a['key']}"] = (
                    f"🟠 {a['key']}: {errors - seen[1]} new error line(s) in its log (last line: {last[:200]})"
                )
            self.errors_seen[a["key"]] = (run.get("file"), errors)
            rec = a.get("recording") or {}
            if rec.get("stale") and a.get("running"):
                found[f"stale:{a['key']}"] = (
                    f"🟠 {a['key']} has written nothing for {int(rec.get('age_s') or 0) // 60} min "
                    "while it should be recording"
                )
            if a.get("trades", True) and a.get("running"):
                running.add(a["key"])
        if algos is not None:
            self.was_running |= running
            for key in self.was_running - running:
                found[f"stopped:{key}"] = f"🟠 {key} stopped running"
        return found

    # --- highlights ---
    async def highlight(self, health: dict | None, algos: list[dict] | None) -> list[str]:
        now = now_ny()
        execs = await self.backend.executions() or []
        positions = await self.backend.positions_or_none() or {}
        lines = [f"**Highlights {now:%a %m-%d %H:%M} ET** · session {market_session(now)}"]
        if health:
            md = health.get("market_data") or {}
            lines.append(
                f"Health: mode {health.get('mode')} · TWS {'up' if health.get('ib_connected') else 'DOWN'}"
                f" · data {'live' if md.get('live') else 'NOT live'}"
            )
        try:
            rows = scorecard.build(self.executions_dir, str(now.date()), live=execs)
        except Exception as e:  # a bad saved file mustn't stop the highlight
            log(f"scorecard failed: {type(e).__name__}: {e}")
            rows = []
        active = [r for r in rows if r["trades"] or r["open"]]
        if active:
            lines.append(
                "Today in USD, the scorecard's way (closed trades, net after fees; test fills left out):"
            )
            for r in active:
                held = f", {len(r['open'])} open lot(s)" if r["open"] else ""
                lines.append(
                    f"• {r['algo']}: {r['trades']} trades {r['net']:+.2f} (fees {r['fees']:.2f}){held}"
                )
            total = sum(r["net"] for r in rows)
            lines.append(f"• **total {total:+.2f}** over {sum(r['trades'] for r in rows)} trades")
        else:
            lines.append("No algo trades today yet.")
        pnl, summary = await self._data("/account/pnl"), await self._data("/account/profile")
        if account := scorecard.account_today(pnl or [], summary or [], execs, now):
            lines.append(f"TWS shows {scorecard.account_line(account)}")
        owner = {sym: a["key"] for a in algos or [] for sym in (a.get("owned") or {})}
        prot = {
            (a["key"], s): p for a in algos or [] for s, p in (a.get("protection") or {}).items()
        }
        held = [(s, p) for s, p in sorted(positions.items()) if p.get("position")]
        if held:
            lines.append("Open positions:")
            for sym, p in held:
                who = owner.get(sym, "manual")
                st = prot.get((who, sym))
                stop = (
                    "stop ok"
                    if st and st.get("status") == "ok"
                    else (st.get("status") if st else "—")
                )
                if st and not st.get("expected"):
                    stop = "no stop by design"
                lines.append(f"• {sym} {float(p['position']):+g} ({who}) · {stop}")
        else:
            lines.append("No open positions.")
        lines.append(f"Fills this hour: {self.fills_this_hour}")
        stale = [a["key"] for a in algos or [] if a.get("run_env_stale")]
        if stale:
            lines.append(f"Needs you: restart to apply settings: {', '.join(stale)}")
        if self.alerts:
            lines.append(f"Open alerts: {len(self.alerts)} (see #alerts)")
        self.last_highlight_ok = await self.send("highlights", lines)
        if self.last_highlight_ok:
            self.fills_this_hour = 0
        return lines

    def _highlight_due(self) -> str | None:
        now = now_ny()
        slot = now.strftime("%Y-%m-%d %H")
        if (
            not is_trading_day(now.date())
            or now.hour not in HIGHLIGHT_HOURS
            or slot == self.hour_posted
        ):
            return None
        return slot

    async def _data(self, path: str) -> list[dict] | None:
        body = await self.backend.get(path, quiet=True)
        return body.get("data") if body and body.get("success") else None

    async def tick(self) -> None:
        await self.poll_fills()
        health = await self.backend.get("/health", quiet=True)
        algos = await self._data("/algos/")
        await self.check_alerts(health, algos, await self._data("/account/pnl"))
        slot = self._highlight_due()
        if slot:
            await self.highlight(health, algos)
            if self.last_highlight_ok or "highlights" not in self.hooks:
                self.hour_posted = slot  # else still due: retried on a later tick this hour
                self._save()

    async def run(self) -> None:
        log(
            f"posting to {', '.join(sorted(self.hooks)) or 'no channel (no webhooks in .env)'} every {POLL_SECONDS:g} s"
        )
        while True:
            started = clock.monotonic()
            try:
                await self.tick()
            except Exception as e:  # keep notifying through a bad poll
                log(f"tick failed: {type(e).__name__}: {e}")
            await asyncio.sleep(max(0.0, POLL_SECONDS - (clock.monotonic() - started)))


async def note(text: str) -> bool:
    """Post one status note to #claude-updates (DISCORD_WEBHOOK_CLAUDE)."""
    n = DiscordNotifier(say=print)  # never the run log: see DiscordNotifier.__init__
    try:
        return await n.send("claude", [text])
    finally:
        await n.close()


def main() -> None:
    if len(sys.argv) > 2 and sys.argv[1] == "note":
        ok = asyncio.run(note(" ".join(sys.argv[2:])))
        print("posted" if ok else "not posted (no DISCORD_WEBHOOK_CLAUDE, or Discord refused)")
        sys.exit(0 if ok else 1)
    run_algo(DiscordNotifier(), log)


if __name__ == "__main__":
    main()
