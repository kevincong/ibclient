"""scripts/agent_smoke.py: its paper-order phase run on the simulated backend, and what stops it.
The real one needs TWS; this checks that the script itself works before it is pointed at it."""

import asyncio
import json
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import agent_smoke
import paper_checks
from backtest import vclock

from agents import config
from agents.journal import Journal
from agents.llm import Claude
from agents.sec import Filing
from tests.test_agents_core import Api, reply
from tests.test_agents_workflow import FRIDAY, NEWS, day, failing, market
from utils import BackendClient


class Script(agent_smoke.Script):
    """In simulated time a model call blocks: the same answers without the await."""

    def create(self, **request):
        call = super().create(**request)
        try:
            call.send(None)
        except StopIteration as done:
            return done.value


@pytest.fixture
def smoke(tmp_path, monkeypatch, capsys):
    """``smoke(prepare)``: (the report's lines, the broker, the excluded fills) of one ``orders`` run."""
    monkeypatch.setattr(agent_smoke, "Script", Script)
    monkeypatch.setattr(
        paper_checks, "check_health", lambda health: []
    )  # the simulator's is smaller
    monkeypatch.setattr(agent_smoke, "EXCLUDED", str(tmp_path / "excluded.json"))

    def run(prepare=None):
        backend = market(tmp_path, [day(99)])

        async def main():
            client = BackendClient(lambda line: None, owner=agent_smoke.OWNER)
            client.http = backend.client()
            if prepare:
                prepare(client)
            report = agent_smoke.Report()
            await agent_smoke.orders(report, client, "XYZ", tmp_path / "work")
            return report.failed

        failed = vclock.run(main(), (FRIDAY + timedelta(minutes=30)).timestamp())
        lines = [
            x for x in capsys.readouterr().out.splitlines() if x[:4] in ("PASS", "FAIL", "SKIP")
        ]
        excluded = tmp_path / "excluded.json"
        rows = json.loads(excluded.read_text()) if excluded.exists() else []
        assert failed == sum(x.startswith("FAIL") for x in lines)
        return lines, backend.broker, rows

    return run


def test_the_order_phase_goes_through_and_ends_flat(smoke):
    lines, broker, excluded = smoke()
    assert [line[:4] for line in lines] == ["PASS"] * 6, lines
    assert not any(p.qty for p in broker.positions.values()) and not broker.live
    assert (
        len(excluded) == 2 and "agent smoke test" in excluded[0]["reason"]
    )  # not in the scorecard
    (trip,) = broker.trips
    assert trip.ref == "algo:agent_smoke" and trip.shares * 99 <= 500


@pytest.mark.parametrize("breaks", ["cancel_confirmed", "place_stop", "fill_limit"])
def test_it_ends_flat_whatever_fails(smoke, breaks):
    def prepare(client):
        failing(client, breaks, "unknown" if breaks == "cancel_confirmed" else None)

    lines, broker, _ = smoke(prepare)
    assert any(line.startswith("FAIL") for line in lines)
    assert lines[-1].startswith("PASS  left flat")
    assert not any(p.qty for p in broker.positions.values()) and not broker.live


@pytest.mark.parametrize(
    "health, why",
    [
        ({"mode": "live_trading"}, "not paper_trading"),
        ({"accounts": ["U1234567"]}, "not a paper"),
        ({"session": "OVERNIGHT"}, "not RTH"),
        ({"market_data": {"live": False}}, "market data not live"),
    ],
)
def test_it_sends_nothing_off_paper_or_outside_the_session(smoke, monkeypatch, health, why):
    from fee_probe import check_health

    good = {"mode": "paper_trading", "accounts": ["DU1"], "ib_connected": True, "session": "RTH"}
    good |= {"market_data": {"live": True}}
    assert check_health(good) == []
    monkeypatch.setattr(paper_checks, "check_health", lambda _: check_health(good | health))
    lines, broker, _ = smoke()
    assert len(lines) == 1 and lines[0].startswith("FAIL") and why in lines[0]
    assert "U1234567" not in lines[0] and broker.orders == {}


def test_the_paid_run_is_a_real_run_of_the_loop(tmp_path, capsys, monkeypatch):
    script = Api(reply(("price", {"symbol": "XYZ"})), reply(("answer", {"price": 41.75})))
    monkeypatch.setattr(
        agent_smoke, "Claude", lambda journal: Claude(journal, client=script.client)
    )
    report = agent_smoke.Report()
    asyncio.run(agent_smoke.claude_run(report, Journal(tmp_path)))
    out = capsys.readouterr().out
    assert report.failed == 0 and out.startswith("PASS  a real run: decided, answer")
    assert script.requests[0]["model"] == config.TRIAGE


@pytest.mark.parametrize(
    "contact, text, says",
    [
        (None, "", "SKIP  news from the SEC: SEC_USER_AGENT isn't set"),
        ("somebody", "word " * 50, "PASS  news from the SEC: 1 filings since"),
        ("somebody", "", "FAIL  news from the SEC: 1 filings since"),  # a filing without its text
        ("somebody", None, "FAIL  news from the SEC: ConnectError: no route"),
    ],
)
def test_the_news_check(monkeypatch, capsys, contact, text, says):
    class Fake:
        def __init__(self, who):
            assert who == contact

        async def filings(self, since):
            if text is None:
                raise httpx.ConnectError("no route")
            return [Filing(replace(NEWS, text=""), "/x", "8-K")]

        async def read(self, filing):
            return replace(NEWS, text=text)

        async def aclose(self):
            pass

    monkeypatch.setattr(agent_smoke, "Edgar", Fake)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    if contact:
        monkeypatch.setenv("SEC_USER_AGENT", contact)
    report = agent_smoke.Report()
    asyncio.run(agent_smoke.news(report))
    assert capsys.readouterr().out.startswith(says)
