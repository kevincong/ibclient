"""Outage spans from the backend's IB connection history (``app/core/conn_events.py``).

``python -m backtest outages [DAY ...]`` lists, per day, the spans the backend
was not trading-ready and how many regular-session minutes they cover, so a
judge or a scorecard reading that day can say which minutes it lost:

- ``down``: no API session to TWS, TWS cut off from IB's servers, or TWS connected but not
  answering (hung; from its first unanswered heartbeat);
- ``off``: the backend wasn't running (a clean stop until the next start);
- ``unknown``: no record (before the first file, or a start whose outcome
  wasn't written);
- ``data lost`` (separate column): connected, but a competing login held the
  live feed, so the algos paused entries.

A day's starting state carries over from the last event of the previous
recorded days (up to a week back). The recording began 2026-12-02: earlier
days are ``unknown``.
"""

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from app.core.market_calendar import NY, RTH_OPEN, is_trading_day, rth_close

DIR = Path(__file__).resolve().parent / "data" / "ib_events"
LOOKBACK_DAYS = 7


@dataclass
class Span:
    start: float  # epoch seconds
    end: float
    state: str  # "down" / "off" / "unknown" / "data lost"
    detail: str = ""


def read(day: str, root: Path = DIR) -> list[dict]:
    path = Path(root) / f"{day}.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue  # a line cut by a crash mid-write
    return sorted(rows, key=lambda r: r.get("ts", 0))


def _step(state: dict, ev: dict) -> None:
    """Apply one event to {link, server, data, detail}."""
    kind = ev.get("event")
    if kind == "start":
        state.update(link="unknown", server=True, data=True, hung=False, detail="")
    elif kind == "stop":
        state.update(link="off", detail="backend stopped")
    elif kind == "connected":
        state.update(link="up", server=True, hung=False, detail="")
    elif kind == "lost":
        state.update(link="down", hung=False, detail="connection lost")
    elif kind == "connect_failed":
        state.update(link="down", detail=str(ev.get("message") or "connect failed"))
    elif kind == "server_lost":
        state.update(server=False)
    elif kind == "server_restored":
        state.update(server=True)
    elif kind == "data_lost":
        state.update(data=False)
    elif kind == "data_restored":
        state.update(data=True)
    elif kind == "unresponsive":
        state.update(hung=True)
    elif kind == "responsive":
        state.update(hung=False)


def _status(state: dict) -> tuple[str, str]:
    """(link status, detail) for the down / off / unknown spans; ("up", "") when ready."""
    if state["link"] == "up":
        if state.get("hung"):
            return "down", "TWS connected but not answering"
        return ("up", "") if state["server"] else ("down", "TWS cut off from IB's servers")
    return state["link"], state["detail"]


def _initial(day: str, root: Path) -> dict:
    state = {"link": "unknown", "server": True, "data": True, "hung": False, "detail": "no record"}
    d = date.fromisoformat(day)
    for back in range(1, LOOKBACK_DAYS + 1):
        rows = read((d - timedelta(days=back)).isoformat(), root)
        if rows:
            for ev in rows:
                _step(state, ev)
            break
    return state


def spans(day: str, root: Path = DIR, now: float | None = None) -> list[Span]:
    """Not-ready spans (down / off / unknown) and data-lost spans within the NY day, merged."""
    d = date.fromisoformat(day)
    t0 = datetime.combine(d, time(0), NY).timestamp()
    t1 = datetime.combine(d + timedelta(days=1), time(0), NY).timestamp()
    if now is not None:
        t1 = min(t1, now)
    state = _initial(day, root)
    out: list[Span] = []

    def add(a: float, b: float, st: dict) -> None:
        if b <= a:
            return
        link, detail = _status(st)
        if link != "up":
            _append(out, Span(a, b, link, detail))
        elif not st["data"]:
            _append(out, Span(a, b, "data lost", "competing login"))

    at = t0
    for ev in read(day, root):
        ts = float(ev.get("ts", t0))
        if ev.get("event") == "unresponsive" and ev.get("since"):
            ts = min(ts, float(ev["since"]))  # the hang began at the first unanswered heartbeat
        ts = min(max(ts, at), t1)
        add(at, ts, state)
        _step(state, ev)
        at = ts
    add(at, t1, state)
    return out


def _append(out: list[Span], s: Span) -> None:
    if out and out[-1].state == s.state and out[-1].detail == s.detail and out[-1].end >= s.start:
        out[-1].end = max(out[-1].end, s.end)
    else:
        out.append(s)


def overlap_minutes(ss: list[Span], a: float, b: float, states: tuple[str, ...]) -> float:
    return sum(max(0.0, min(s.end, b) - max(s.start, a)) for s in ss if s.state in states) / 60


def rth_window(day: str) -> tuple[float, float] | None:
    d = date.fromisoformat(day)
    if not is_trading_day(d):
        return None
    return (
        datetime.combine(d, RTH_OPEN, NY).timestamp(),
        datetime.combine(d, rth_close(d), NY).timestamp(),
    )


def _hm(ts: float) -> str:
    return datetime.fromtimestamp(ts, NY).strftime("%H:%M:%S")


def report(days: list[str], root: Path = DIR, now: float | None = None) -> str:
    lines = []
    for day in days:
        ss = spans(day, root, now)
        rth = rth_window(day)
        if rth is not None:
            a, b = rth
            if now is not None:
                b = min(b, now)
            blind = overlap_minutes(ss, a, b, ("down", "off", "unknown"))
            lost = overlap_minutes(ss, a, b, ("data lost",))
            lines.append(
                f"{day}: regular session {blind:.0f} min not ready"
                f" (down {overlap_minutes(ss, a, b, ('down',)):.0f}, off"
                f" {overlap_minutes(ss, a, b, ('off',)):.0f}, unknown"
                f" {overlap_minutes(ss, a, b, ('unknown',)):.0f}), data lost {lost:.0f} min"
            )
        else:
            lines.append(f"{day}: not a trading day")
        if not ss:
            lines.append("  connected all day")
        for s in ss:
            mins = (s.end - s.start) / 60
            detail = f": {s.detail}" if s.detail else ""
            lines.append(f"  {_hm(s.start)}-{_hm(s.end)} {s.state} {mins:.1f} min{detail}")
        lines += runtime_lines(day, root)
    return "\n".join(lines)


def runtime_sessions(day: str, root: Path = DIR) -> list[dict]:
    """The day's IB sessions with their last ``runtime`` counts (a session's counts only
    grow, so its last row is its total so far), in order of their start."""
    last: dict = {}
    for ev in read(day, root):
        if ev.get("event") == "runtime" and ev.get("since"):
            last[(ev.get("pid"), ev["since"])] = ev
    return sorted(last.values(), key=lambda e: e["since"])


def runtime_lines(day: str, root: Path = DIR) -> list[str]:
    out = []
    for ev in runtime_sessions(day, root):
        r = ev.get("requests") or {}
        problems = ", ".join(
            f"{r[k]} {k.replace('_', ' ')}" for k in ("timed_out", "refused", "failed") if r.get(k)
        )
        codes = sorted((ev.get("errors") or {}).items(), key=lambda kv: -kv[1])[:5]
        out.append(
            f"  IB session since {str(ev['since'])[11:19]} (to {ev['ny'][11:19]}, {ev.get('reason')}):"
            f" {r.get('opened', 0)} requests, {r.get('answered', 0)} answered"
            + (f", {problems}" if problems else "")
            + (f", throttled {ev['throttle_starts']}x" if ev.get("throttle_starts") else "")
            + (f"; errors {' '.join(f'{c}x{n}' for c, n in codes)}" if codes else "")
        )
    return out


def latest_day(root: Path = DIR) -> str | None:
    files = sorted(Path(root).glob("*.jsonl"))
    return files[-1].stem if files else None
