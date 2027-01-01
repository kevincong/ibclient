"""The agent's decisions on the dashboard (GET /agents/decisions), read back from the journal the real agent
writes on the simulated market: a change of its format shows here, not on the dashboard."""

import json
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta

import pytest

from app.services.algos import agent_service
from conftest import api_request
from tests.agent_desk.test_agents_core import reply, routine, worth
from tests.agent_desk.test_agents_workflow import (
    MONDAY,
    NEWS,
    World,
    day,
    market,
    opens,
    passes,
    until,
)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """``world(*script, sorts=())``: an agent whose journal the route reads."""
    monkeypatch.setattr(agent_service, "JOURNAL", tmp_path / "journal")

    def build(*script, **kwargs):
        return World(tmp_path, market(tmp_path, [day(100), day(101, MONDAY)]), *script, **kwargs)

    return build


def shown(query=""):
    answer = api_request("GET", f"/agents/decisions{query}")
    assert answer.status_code == 200, answer.text
    return answer.json()["data"]


def studies(w, *news):
    async def body(desk, account):
        for event in news:
            await desk.study(event)

    w.run(body)


def test_a_piece_of_news_is_one_row(world):
    """The first look and the study, with what both cost."""
    w = world(passes(chance=0.56, direction="down"), sorts=[worth("New results.")])
    studies(w, NEWS)
    d = shown()
    (row,) = d["rows"]
    assert row.pop("cost_usd") == pytest.approx(0.01435)
    assert d["cost_usd"] == pytest.approx(0.01435)
    assert row == {
        "id": "n1", "time": "2026-11-13T09:40:00-05:00", "kind": "news", "symbol": "XYZ",
        "title": "XYZ raises its outlook", "said": "passed", "reason": "Outlook raised.",
        "direction": "down", "chance": 0.56, "days": 5, "first_look": "New results.",
        "refused": [], "result": None, "ended": None,
    }  # fmt: skip


def test_a_position_from_its_opening_to_its_close(world):
    close = reply(("close_position", {"reason": "The outlook was cut."}))
    w = world(opens(), reply(("keep_position", {"reason": "As expected."})), close)

    async def body(desk, account):
        await desk.study(NEWS)
        await until(MONDAY + timedelta(hours=1))
        await desk.review("XYZ")
        await desk.review("XYZ", replace(NEWS, id="n2", title="XYZ cuts its outlook"))

    w.run(body)
    closed, kept, opened = shown()["rows"]  # the latest first
    assert (opened["said"], opened["kind"]) == ("opened", "news")
    assert opened["result"]["shares"] == 19 and opened["result"]["close_by"] == "2026-11-20"
    assert (kept["said"], kept["kind"], kept["title"]) == ("kept", "review", None)
    assert (closed["said"], closed["title"]) == ("closed", "XYZ cuts its outlook")
    assert closed["result"]["closed_shares"] == 19 and closed["chance"] is None


def test_what_was_refused_and_what_failed_is_said(world):
    """Two shorts: the account says no to the first, and the API is down for the second."""
    w = world(opens(direction="down"), passes(), 529, sorts=[worth(), worth("A deal."), routine()])

    async def body(desk, account):
        async def restricted(symbol):
            return True

        account.backend.ssr = restricted
        await desk.study(NEWS)
        await desk.study(replace(NEWS, id="n2"))
        await desk.study(replace(NEWS, id="n3"))

    w.run(body)
    third, second, first = shown()["rows"]
    assert first["said"] == "passed" and first["refused"] == ["XYZ can't be sold short today."]
    assert second["said"] is None and second["reason"].startswith("failed: Claude API error")
    assert second["first_look"] == "A deal."
    assert (third["said"], third["chance"], third["reason"]) == (
        "routine", None, "A buyback that is already running.",
    )  # fmt: skip


def test_a_refused_order_without_a_decision_after_it(world):
    w = world(opens(direction="down"), reply("Hm."), reply("Hm."))

    async def body(desk, account):
        async def restricted(symbol):
            return True

        account.backend.ssr = restricted
        await desk.study(NEWS)

    w.run(body)
    (row,) = shown()["rows"]
    assert row["said"] is None and row["refused"] == ["XYZ can't be sold short today."]
    assert row["reason"] == "no decision: it stopped without calling open_position or pass_event"


def test_news_studied_again_later_is_the_latest(world):
    """The API was down at the first try. Both tries of the first look cost."""
    other = replace(NEWS, id="n2", title="Something else")
    w = world(529, passes(), passes())
    studies(w, NEWS, other, NEWS)
    again, second = shown()["rows"]
    assert (again["id"], again["said"], second["id"]) == ("n1", "passed", "n2")
    assert again["cost_usd"] == pytest.approx(second["cost_usd"] + 0.00035)


def test_news_the_first_reader_passed_on_waits_for_its_study(world, tmp_path):
    w = world(passes(), sorts=[worth("New results.")])
    studies(w, NEWS)
    (runs,) = (tmp_path / "journal").glob("*/runs.jsonl")
    runs.write_text(
        runs.read_text().splitlines()[0] + "\n" + '{"kind": "study", "eve'
    )  # half a line
    (row,) = shown()["rows"]
    assert (row["said"], row["reason"]) == ("waiting", "New results.")


def test_a_forecast_that_ended_says_how(world, tmp_path):
    w = world(passes())
    studies(w, NEWS)
    run = w.journal("runs.jsonl")[-1]["id"]
    later = tmp_path / "journal" / "2099-01-02"
    later.mkdir()
    ended = {"run": run, "last": "2026-11-20", "stock": -0.03, "market": 0.01}
    (later / "scores.jsonl").write_text(json.dumps(ended) + "\n")
    (row,) = shown()["rows"]
    assert row["ended"] == {"stock": -0.03, "market": 0.01}


def test_the_days_and_how_many_filings_were_looked_at(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_service, "JOURNAL", tmp_path)
    assert shown() == {
        "day": None, "days": [], "rows": [], "looked_at": 0, "tradable": 0, "cost_usd": 0.0,
    }  # fmt: skip
    looks = [
        {"event": "a", "not_now": "no price"},
        {"event": "a", "moved": 1.2},
        {"event": "b", "not_traded": "a fund"},
    ]
    for name in ("2026-12-23", "2026-12-24"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "runs.jsonl").write_text("")
    (tmp_path / "2026-12-23" / "events.jsonl").write_text("\n".join(map(json.dumps, looks)))
    assert (shown()["day"], shown()["days"]) == ("2026-12-24", ["2026-12-23", "2026-12-24"])
    d = shown("?day=2026-12-23")
    assert (d["day"], d["looked_at"], d["tradable"]) == ("2026-12-23", 2, 1)
    for query, status in (("?day=2026-12-22", 404), ("?day=..", 422)):
        assert api_request("GET", f"/agents/decisions{query}").status_code == status


def test_the_backend_shows_them_without_the_agents_sdk():
    """The Docker image doesn't have it."""
    code = (
        "import sys; import app.api.agents; assert not {'agents', 'anthropic'} & set(sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=agent_service.JOURNAL.parents[2])
