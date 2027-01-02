"""Share-sale filings: the SEC's list of one company, the route, the algos' client and the simulator."""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from backtest.sim.server import ApiError, SimBackend

import main
from agents import sec
from app.core.market_calendar import NY
from app.services.company import share_sales_service as module
from utils import BackendClient

SINCE = datetime(2026, 12, 21, 16, 0, tzinfo=NY)


def filed(form: str, at: str, *items: str) -> str:
    told = "".join(f"&lt;br&gt;Item {i}: Some Heading" for i in items)
    return (
        f'<entry><category label="form type" term="{form}" /><summary type="html">{told}</summary>'
        f"<updated>{at}:00-05:00</updated></entry>"
    )


def listed(*entries: str) -> bytes:
    return f'<feed xmlns="http://www.w3.org/2005/Atom">{"".join(entries)}</feed>'.encode()


class Site:
    def __init__(self, *pages: bytes, status: int = 200) -> None:
        self.pages, self.status, self.asked = pages, status, []

    def __call__(self, request):
        if request.url.path == sec.SYMBOLS:
            return httpx.Response(200, json={"data": [[7, "Acme", "ACME", "NYSE"]]})
        page = int(request.url.params["start"]) // 100
        self.asked.append((request.url.params["CIK"], page))
        return httpx.Response(self.status, content=self.pages[min(page, len(self.pages) - 1)])


def ask(site, symbol="ACME", since=SINCE):
    async def go():
        edgar = sec.Edgar("me", httpx.MockTransport(site))
        try:
            return await edgar.share_sales(symbol, since)
        finally:
            await edgar.aclose()

    return asyncio.run(go())


def test_only_what_sells_shares_after_the_time_counts(monkeypatch):
    monkeypatch.setattr(sec, "PAUSE_S", 0)
    site = Site(
        listed(
            filed("4", "2026-12-22T08:00"),
            filed("424B2", "2026-12-22T07:50"),
            filed("8-K", "2026-12-22T07:30", "3.02", "9.01"),
            filed("8-K", "2026-12-22T07:20", "2.02"),
            filed("424B5", "2026-12-21T17:05"),
            filed("S-3ASR", "2026-12-21T15:59"),
        )
    )
    found = ask(site)
    assert [(f, f"{t:%d %H:%M}") for f, t in found] == [("8-K", "22 07:30"), ("424B5", "21 17:05")]
    assert site.asked == [("0000000007", 0)]
    assert ask(site, "NOPE") is None


def test_a_bank_with_hundreds_of_filings_is_read_on_and_then_given_up(monkeypatch):
    monkeypatch.setattr(sec, "PAUSE_S", 0)
    notes = listed(*[filed("424B2", "2026-12-22T07:50")] * 100)
    last = listed(filed("424B5", "2026-12-22T07:00"), filed("4", "2026-12-20T07:00"))
    assert [f for f, _ in ask(Site(notes, last))] == ["424B5"]
    assert ask(Site(notes)) is None, "unknown, never 'none'"


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "me")
    monkeypatch.setattr(sec, "PAUSE_S", 0)
    monkeypatch.setattr(module, "PAUSE_S", 0)
    made = module.ShareSalesService()
    monkeypatch.setattr("app.api.news.share_sales_service", made)
    return made


def client() -> BackendClient:
    made = BackendClient(log=lambda _: None)
    made.http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    )
    return made


def test_the_algos_get_the_filings_through_the_route_and_ask_the_sec_once(service):
    site = Site(listed(filed("424B5", "2026-12-21T17:05")))

    async def go():
        service._edgar = sec.Edgar("me", httpx.MockTransport(site))
        ask = client()
        twice = await asyncio.gather(ask.share_sales("ACME", SINCE), ask.share_sales("ACME", SINCE))
        unknown = await ask.share_sales("NOPE", SINCE)
        later = await ask.share_sales("ACME", SINCE + timedelta(hours=2))
        await ask.aclose()
        return twice, unknown, later

    twice, unknown, later = asyncio.run(go())
    assert twice == [[{"form": "424B5", "time": "2026-12-21T17:05:00-05:00"}]] * 2
    assert unknown is None and later == [] and len(site.asked) == 2


def test_a_passing_error_is_asked_again(service, monkeypatch):
    site = Site(listed(filed("424B5", "2026-12-21T17:05")), status=502)
    wait = asyncio.sleep

    async def better(seconds):
        if site.asked:
            site.status = 200
        await wait(0)

    monkeypatch.setattr(module.asyncio, "sleep", better)

    async def go():
        service._edgar = sec.Edgar("me", httpx.MockTransport(site))
        return await client().share_sales("ACME", SINCE)

    assert len(asyncio.run(go())) == 1 and len(site.asked) == 2


@pytest.mark.parametrize(
    "site", [Site(b"", status=403), Site(b"<html>busy")], ids=["403", "no XML"]
)
def test_a_sec_that_cant_be_read_is_a_503(service, site):
    async def go():
        service._edgar = sec.Edgar("me", httpx.MockTransport(site))
        ask = client()
        answer = await ask.http.get("/news/share-sales/ACME", params={"since": "2026-12-21T16:00"})
        return answer, await ask.share_sales("ACME", SINCE)

    answer, seen = asyncio.run(go())
    assert answer.status_code == 503 and "SEC" in answer.json()["detail"] and seen is None


def test_without_a_contact_the_sec_isnt_asked(service, monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT")
    assert asyncio.run(client().share_sales("ACME", SINCE)) is None


def test_the_simulator_knows_only_what_was_filed_by_then(tmp_path):
    sales = {"ACME": [["2026-12-22T12:05:00+00:00", "424B5"], ["2026-12-22T15:00:00+00:00", "S-3"]]}
    (tmp_path / "share_sales.json").write_text(json.dumps(sales))
    sim = SimBackend.__new__(SimBackend)
    sim._sales, sim.market = None, SimpleNamespace(store=SimpleNamespace(root=str(tmp_path)))
    now = datetime(2026, 12, 22, 9, 45, tzinfo=NY).timestamp()
    got = sim._share_sales("ACME", SINCE.isoformat(), now)["filings"]
    assert got == [{"form": "424B5", "time": "2026-12-22T07:05:00-05:00"}]
    with pytest.raises(ApiError):
        sim._share_sales("NOPE", SINCE.isoformat(), now)
