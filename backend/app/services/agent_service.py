"""What the trading agents read, said and did, day by day, for the dashboard.

Read from the journal they keep (``backend/agents/journal.py`` says what each file holds): the backend
never imports the agents themselves, whose SDK it doesn't have."""

import contextlib
import json
from datetime import datetime
from pathlib import Path

from app.core.errors import NotFoundError
from app.core.market_calendar import NY

JOURNAL = Path(__file__).resolve().parents[2] / "backtest" / "data" / "agent_desk"
SAID = {
    "routine": "routine",
    "worth_reading": "waiting",  # for the study
    "pass_event": "passed",
    "open_position": "opened",
    "keep_position": "kept",
    "tighten_stop": "tightened",
    "close_position": "closed",
    "take_side": "called",  # a results release: a direction until the next close
    "stay_out": "passed",
}


def decisions(day: str | None = None) -> dict:
    """One row per piece of news (the first reader's look and the study of it together) and one per
    review of a position, the latest first. ``day`` defaults to the last day with any."""
    days = sorted(path.parent.name for path in JOURNAL.glob("*/runs.jsonl"))
    if day is not None and day not in days:
        raise NotFoundError(f"the agents decided nothing on {day}")
    if not days:
        return {"day": None, "days": [], "rows": [], "looked_at": 0, "tradable": 0, "cost_usd": 0.0}
    folder = JOURNAL / (day or days[-1])
    cost: dict[str, float] = {}
    for call in _rows(folder / "calls.jsonl"):
        cost[call["run"]] = cost.get(call["run"], 0.0) + float(call.get("cost_usd") or 0)
    ended = {r["run"]: r for path in JOURNAL.glob("*/scores.jsonl") for r in _rows(path)}
    orders = {o["run"]: o for o in _rows(folder / "orders.jsonl") if "run" in o}
    rows: dict[str, dict] = {}
    for run in _rows(folder / "runs.jsonl"):
        key = run["id"] if run["kind"] == "review" else run["event"]
        # Taken out and put back: the order is that of the last word on it.
        row = rows.pop(key, None) or {"id": key, "first_look": None, "cost_usd": 0.0}
        rows[key] = row | _row(run, ended.get(run["id"]), orders.get(run["id"]))
        rows[key]["cost_usd"] = row["cost_usd"] + cost.get(run["id"], 0.0)
    looks = _rows(folder / "events.jsonl")
    return {
        "day": folder.name,
        "days": days,
        "rows": list(rows.values())[::-1],
        "looked_at": len({look["event"] for look in looks}),
        "tradable": len({look["event"] for look in looks if "moved" in look}),
        "cost_usd": sum(cost.values()),
    }


def _row(run: dict, ended: dict | None, order: dict | None) -> dict:
    """``order``: of a results release, sent after its run ended; the others' are the run's result."""
    calls = run["tool_calls"]
    answer = calls[-1]["input"] if run["outcome"] == "decided" else {}
    row = {
        "time": datetime.fromtimestamp(run["time"], NY).isoformat(timespec="seconds"),
        "kind": "review" if run["kind"] == "review" else "news",
        "symbol": run["symbol"],
        "title": _title(run),
        # None: no decision, ``reason`` says why
        "said": SAID.get(run["reason"]) if answer else None,
        "reason": answer.get("reason") or f"{run['outcome']}: {run['reason']}",
        "direction": answer.get("direction"),
        "chance": answer.get("chance"),
        "days": 0 if answer and run["kind"] == "release" else answer.get("hold_days"),
        "refused": [c["output"] for c in calls if not c["ok"]]
        + ([order["why"]] if order and not order["ok"] else []),
        "result": next((x for x in (run["result"], order) if isinstance(x, dict)), None),
        "ended": ended and {"stock": ended["stock"], "market": ended["market"]},
    }
    return row | ({"first_look": answer["reason"]} if run["reason"] == "worth_reading" else {})


def _title(run: dict) -> str | None:
    """The news' title as the model was shown it (``agents/desk.py`` ``as_news``: one JSON value)."""
    _, _, shown = run["messages"][0]["content"].partition(":\n")
    with contextlib.suppress(ValueError, KeyError, TypeError):
        return json.JSONDecoder().raw_decode(shown)[0]["title"]
    return None


def _rows(path: Path) -> list[dict]:
    """A file's rows. A line still being written, or cut short by a crash, is left out."""
    rows = []
    for line in path.read_text().splitlines() if path.exists() else ():
        with contextlib.suppress(ValueError):
            rows.append(json.loads(line))
    return rows
