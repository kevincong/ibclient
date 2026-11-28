"""Discord notifier — fills, hourly highlights and alerts for the phone.

It places no orders. It reads the backend (``/orders/executions``,
``/health``, ``/algos/``, ``/positions/``) and posts to the user's private
Discord server through incoming webhooks, one per channel, from the repo-root
``.env`` (git-ignored; never logged):

- ``DISCORD_WEBHOOK_FILLS``: every new fill (time, algo, symbol, side,
  shares, price, commission; IB's realized P&L on a closing fill), batched
  per poll so a bracket entry is one message. Each fill is posted once: the
  execIds already sent are kept in ``logs/discord_notifier.state.json``.
- ``DISCORD_WEBHOOK_HIGHLIGHTS``: once an hour (DN_HIGHLIGHT_HOURS, default
  04-20 New York time) on trading days: health, today's realized P&L per algo
  from the fills, open positions with their owner and stop status, the hour's
  fill count, and anything that needs the user.
- ``DISCORD_WEBHOOK_ALERTS``: at once, and again every DN_REALERT_MINUTES
  while it lasts: TWS / IB server disconnected, market data not live during a
  session, an owned position whose stops cover it not exactly once (where a
  stop is expected), an algo that stopped running.

A channel without a webhook is skipped. The account number is never posted.

Run (backend must be up):
    python backend/algo/utils/discord_notifier.py
"""

import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# isort: split
import httpx
from dotenv import dotenv_values

from utils import BackendClient, clock, fills, make_logger, now_ny, run_algo, run_logger
from utils import session as market_session

# isort: split
from app.core.market_calendar import NY, is_trading_day

ENV_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    ".env",
)
CHANNELS = ("fills", "highlights", "alerts")
POLL_SECONDS = float(os.environ.get("DN_POLL_SECONDS", "5"))
HIGHLIGHT_HOURS = range(*[int(x) for x in os.environ.get("DN_HIGHLIGHT_HOURS", "4,21").split(",")])
REALERT_MINUTES = float(os.environ.get("DN_REALERT_MINUTES", "30"))
LIMIT = 1900  # Discord allows 2000 characters per message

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
    return ref[len("algo:") :] if ref.startswith("algo:") else (ref or "manual (TWS)")


def format_fill(e: dict) -> str:
    """One fill on one line (New York time)."""
    t = datetime.fromisoformat(e["time"]).astimezone(NY).strftime("%H:%M:%S")
    side = "BUY" if str(e.get("side", "")).upper() in ("BOT", "BUY") else "SELL"
    shares = float(e.get("shares") or 0)
    line = f"`{t}` **{_algo(e.get('orderRef'))}** {side} {shares:g} {e['symbol']} @ {float(e['price']):.2f}"
    fee = e.get("commission")
    line += f" · fee {fee:.2f}" if fee is not None else " · fee pending"
    pnl = e.get("realizedPNL")
    if pnl:
        line += f" · realized **{pnl:+.2f}**"
    return line


class DiscordNotifier:
    def __init__(self, send: Callable[[str, str], Awaitable[bool]] | None = None) -> None:
        self.backend = BackendClient(log=log)
        self.hooks = webhooks()
        self._send = send or self._post
        self._http = httpx.AsyncClient(timeout=20)
        self.state_path = os.path.join(run_logger.LOG_DIR, "discord_notifier.state.json")
        self.sent: set[str] = set()
        self.alerts: dict[str, float] = {}  # alert key -> last posted (monotonic)
        self.was_running: set[str] = set()
        self.hour_posted: str | None = None
        self.fills_this_hour = 0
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
                log(f"{channel}: Discord answered {r.status_code}")
                return False
            except httpx.HTTPError as e:
                log(f"{channel}: post failed ({type(e).__name__})")
                await asyncio.sleep(2)
        return False

    async def send(self, channel: str, lines: list[str]) -> bool:
        ok = True
        for msg in chunks(lines):
            ok = await self._send(channel, msg) and ok
            await asyncio.sleep(0)  # yield between messages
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
        if await self.send("fills", [format_fill(e) for e in new]) or "fills" not in self.hooks:
            self.sent.update(e["execId"] for e in new)
            self.fills_this_hour += len(new)
            self._save()

    # --- alerts ---
    def _due(self, key: str) -> bool:
        last = self.alerts.get(key)
        return last is None or clock.monotonic() - last >= REALERT_MINUTES * 60

    async def check_alerts(self, health: dict | None, algos: list[dict] | None) -> list[str]:
        now = now_ny()
        found: dict[str, str] = {}
        if health is None:
            found["backend"] = "🔴 Backend not answering /health"
        else:
            if not health.get("ib_connected"):
                found["tws"] = "🔴 TWS / IB Gateway disconnected"
            elif health.get("ib_server_connected") is False:
                found["ib_server"] = "🔴 TWS cut off from IB's servers"
            md = health.get("market_data") or {}
            if md.get("live") is False and market_session(now) != "CLOSED":
                found["data"] = (
                    f"🟠 Market data not live ({', '.join(md.get('blocked') or []) or 'competing login?'}): algos pause entries"
                )
        running = set()
        for a in algos or []:
            if not a.get("trades", True):
                continue
            if a.get("running"):
                running.add(a["key"])
            for sym, p in (a.get("protection") or {}).items():
                if p.get("expected") and p.get("status") in ("none", "over", "under"):
                    what = {
                        "none": "has NO stop",
                        "over": "has stops for MORE than its shares",
                        "under": "is only partly covered by stops",
                    }[p["status"]]
                    found[f"prot:{a['key']}:{sym}"] = (
                        f"🔴 {a['key']}: {sym} {p.get('shares', 0):g} sh {what}"
                    )
        if algos is not None:
            for key in self.was_running - running:
                found[f"stopped:{key}"] = f"🟠 {key} stopped running"
            self.was_running = running
        lines = []
        for key, text in found.items():
            if self._due(key):
                self.alerts[key] = clock.monotonic()
                lines.append(text)
        for key in list(self.alerts):
            if key not in found:
                del self.alerts[key]  # cleared: a new occurrence alerts at once
        if lines:
            await self.send("alerts", lines)
        return lines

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
        refs = sorted(
            {e.get("orderRef") for e in execs if (e.get("orderRef") or "").startswith("algo:")}
        )
        if refs:
            lines.append("Today's realized P&L (after fees, from the fills):")
            total = 0.0
            for ref in refs:
                pnl = fills.realized_today(execs, ref, now)
                n = sum(1 for e in execs if e.get("orderRef") == ref)
                total += pnl
                lines.append(f"• {_algo(ref)}: {pnl:+.2f} ({n} fills)")
            lines.append(f"• **total {total:+.2f}**")
        else:
            lines.append("No algo fills today yet.")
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
        await self.send("highlights", lines)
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

    async def tick(self) -> None:
        await self.poll_fills()
        health = await self.backend.get("/health", quiet=True)
        data = await self.backend.get("/algos/", quiet=True)
        algos = data.get("data") if data and data.get("success") else None
        await self.check_alerts(health, algos)
        slot = self._highlight_due()
        if slot:
            await self.highlight(health, algos)
            self.hour_posted = slot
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


def main() -> None:
    run_algo(DiscordNotifier(), log)


if __name__ == "__main__":
    main()
