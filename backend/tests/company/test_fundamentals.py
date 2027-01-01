"""Company figures: what was known on a day, the service and its route, the build from the SEC's file."""

import asyncio
import io
import json
import zipfile

import httpx
import pytest
from backtest.sources import fundamentals as build
from fastapi.testclient import TestClient

from app.core.company import fundamentals as rules
from app.core.errors import BadRequestError, NotFoundError
from app.services.company import fundamentals_service as service_module
from app.services.company.fundamentals_service import FundamentalsService

REVENUE = "RevenueFromContractWithCustomerExcludingAssessedTax"
Q = [("2025-01-01", "2025-03-31"), ("2025-04-01", "2025-06-30"), ("2025-07-01", "2025-09-30"),
     ("2025-10-01", "2025-12-31"), ("2026-01-01", "2026-03-31"), ("2026-04-01", "2026-06-30")]  # fmt: skip
FILED = ["2025-05-05", "2025-08-05", "2025-11-05", "2026-02-20", "2026-05-05", "2026-08-05"]


def fact(end, val, filed, start=None, form="10-Q"):
    return {"end": end, "val": val, "filed": filed, "form": form} | (
        {"start": start} if start else {}
    )


def company():
    """Quarters of 100, 110 ... 150; the fourth only inside the year; cash flow as running totals."""
    revenue = [fact(e, 100 + 10 * n, FILED[n], s) for n, (s, e) in enumerate(Q) if n != 3]
    revenue.append(fact("2025-12-31", 460, FILED[3], "2025-01-01", "10-K"))
    flow = [fact(Q[n][1], v, FILED[n], "2025-01-01") for n, v in enumerate((20, 45, 75, 100))]
    flow += [fact(Q[4][1], 30, FILED[4], Q[4][0]), fact(Q[5][1], 65, FILED[5], Q[4][0])]
    profit = [fact(e, 10 + n, FILED[n], s) for n, (s, e) in enumerate(Q)]
    diluted = [fact(e, 50.0, FILED[n], s) for n, (s, e) in enumerate(Q)]
    return {
        "us-gaap": {
            REVENUE: {"units": {"USD": revenue}},
            "NetIncomeLoss": {"units": {"USD": profit}},
            "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": flow}},
            "WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": diluted}},
            "Assets": {"units": {"USD": [fact(e, 1000 + n, FILED[n]) for n, (_, e) in enumerate(Q)]}},
            "SomethingElse": {"units": {"USD": [fact("2025-03-31", 1, FILED[0])]}},
        },
        "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [fact("2026-07-30", 48, FILED[5])]}}},
    }  # fmt: skip


def known(day, facts=None, **kw):
    return rules.known_on(rules.rows_of(facts or company()), day, **kw)


# ---- what was known when


def test_a_figure_counts_from_the_day_after_it_was_filed():
    assert known(FILED[0]) is None  # filed that day, most likely after the close
    assert known("2025-05-06")["latest"]["revenue"] == 100
    on_the_day = known(FILED[5])
    assert on_the_day["quarter_end"] == "2026-03-31" and on_the_day["last_filed"] == FILED[4]
    after = known("2026-08-06")
    assert after["quarter_end"] == "2026-06-30" and after["quarter_age_days"] == 37


def test_quarters_a_year_ago_and_four_together():
    got = known("2026-08-06", history=3)
    assert got["latest"]["revenue"] == 150 and got["year_ago"]["revenue"] == 110
    assert got["growth"]["revenue"] == pytest.approx(150 / 110 - 1)
    assert (
        got["four_quarters"]["revenue"] == 120 + 130 + 140 + 150
    )  # 130 = the year less its three quarters
    assert [q["end"] for q in got["quarters"]] == ["2026-06-30", "2026-03-31", "2025-12-31"]
    assert got["balance"]["assets"] == 1005 and got["currency"] == "USD"
    assert got["latest"]["gross_profit"] is None  # not reported is None, never 0


def test_running_totals_become_quarters():
    flows = {q["end"]: q["operating_cash"] for q in known("2026-08-06", history=6)["quarters"]}
    assert flows == {"2025-03-31": 20, "2025-06-30": 25, "2025-09-30": 30, "2025-12-31": 25,
                     "2026-03-31": 30, "2026-06-30": 35}  # fmt: skip


def test_a_missing_quarter_leaves_the_year_unknown():
    facts = company()
    values = facts["us-gaap"][REVENUE]["units"]["USD"]
    values[:] = [v for v in values if v["end"] != "2025-09-30"]
    got = known("2026-08-06", facts)
    assert got["latest"]["revenue"] == 150 and got["four_quarters"]["revenue"] is None


def test_a_correction_counts_from_its_own_day():
    facts = company()
    s, e = Q[4]
    facts["us-gaap"][REVENUE]["units"]["USD"].append(fact(e, 135, "2026-07-01", s, "10-Q/A"))
    assert known("2026-07-01", facts)["latest"]["revenue"] == 140
    assert known("2026-07-02", facts)["latest"]["revenue"] == 135


def test_a_repeated_figure_adds_no_row():
    facts = {"us-gaap": {"Assets": {"units": {"USD": [
        fact("2025-03-31", 7, "2025-05-05"), fact("2025-03-31", 7, "2026-05-05"),
        fact("2025-03-31", 8, "2026-08-05")]}}}}  # fmt: skip
    assert [(r[5], r[6]) for r in rules.rows_of(facts)] == [
        (7.0, "2025-05-05"),
        (8.0, "2026-08-05"),
    ]


def test_the_name_with_the_latest_figure_wins_and_older_quarters_come_from_the_other():
    facts = company()
    old = facts["us-gaap"][REVENUE]["units"]["USD"]
    recent = [v for v in old if v["end"] >= "2026"]
    old[:] = [v for v in old if v["end"] < "2026"]
    facts["us-gaap"]["Revenues"] = {"units": {"USD": recent}}
    got = known("2026-08-06", facts)
    assert got["latest"]["revenue"] == 150 and got["year_ago"]["revenue"] == 110


def test_growth_needs_a_positive_base():
    facts = company()
    facts["us-gaap"]["NetIncomeLoss"]["units"]["USD"][1]["val"] = -5
    got = known("2026-08-06", facts)
    assert got["year_ago"]["net_income"] == -5 and got["growth"]["net_income"] is None


def test_a_share_count_in_the_wrong_unit_is_left_out():
    facts = company()
    assert known("2026-08-06", facts)["balance"]["shares"] == 48
    facts["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"][0]["val"] = 48_000
    assert known("2026-08-06", facts)["balance"]["shares"] is None


def test_a_foreign_company_with_yearly_figures_in_two_currencies():
    def years(k):
        return [
            fact(f"{y}-12-31", k * y, f"{y + 1}-04-15", f"{y}-01-01", "20-F") for y in (2024, 2025)
        ]

    # Dollars only as a convenience, for the year before: the company's own currency is the newer one.
    facts = {"ifrs-full": {"Revenue": {"units": {"USD": years(1)[:1], "TWD": years(30)}},
                           "Assets": {"units": {"TWD": [fact("2025-12-31", 5, "2026-04-15")]}}}}  # fmt: skip
    got = known("2026-08-06", facts)
    assert got["quarter_end"] is None and got["latest"]["revenue"] is None and got["quarters"] == []
    assert got["four_quarters"]["revenue"] == 30 * 2025 and got["four_quarters_end"] == "2025-12-31"
    assert got["currency"] == "TWD"
    facts["ifrs-full"]["Assets"]["units"] = {"USD": [fact("2025-12-31", 5, "2026-04-15")]}
    assert known("2026-08-06", facts)["currency"] is None  # two currencies: said, not mixed up


# ---- the build


def archive(companies):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for cik, facts in companies.items():
            z.writestr(f"CIK{cik:010d}.json", json.dumps({"cik": cik, "facts": facts}))
    return out.getvalue()


LISTED = {"fields": ["cik", "name", "ticker", "exchange"],
          "data": [[320, "Apple", "AAPL", "Nasdaq"], [7, "Berkshire", "BRK-B", "NYSE"], [7, "Berkshire", "BRK-A", "NYSE"],
                   [9, "A fund", "SPY", "NYSE"]]}  # fmt: skip


class Sec:
    """www.sec.gov, as far as the build uses it."""

    def __init__(self, companies, time="Fri, 25 Dec 2026 05:13:10 GMT"):
        self.body, self.time, self.status, self.asked = archive(companies), time, 200, []

    def __call__(self, request):
        self.asked.append(request)
        if request.url.path == build.FACTS:
            return httpx.Response(
                self.status, content=self.body, headers={"last-modified": self.time}
            )
        return httpx.Response(200, json=LISTED)

    def update(self, folder, **kw):
        said = []
        done = build.update("A Name a@b.example", str(folder), transport=httpx.MockTransport(self),
                            say=said.append, **kw)  # fmt: skip
        return done, said


@pytest.fixture
def folder(tmp_path):
    done, said = Sec({320: company(), 7: company(), 555: company()}).update(tmp_path)
    assert done and "2 companies" in said[0]  # 555 has no symbol
    return tmp_path


def test_the_build_leaves_only_the_table(folder):
    assert sorted(p.name for p in folder.iterdir()) == ["facts.parquet", "index.json"]
    status = FundamentalsService(str(folder)).status()
    assert (status["companies"], status["last_filed"]) == (2, FILED[5])


def test_every_request_goes_to_the_sec_with_the_contact(tmp_path):
    sec = Sec({320: company()})
    sec.update(tmp_path)
    assert {(r.url.host, r.headers["user-agent"]) for r in sec.asked} == {
        ("www.sec.gov", "A Name a@b.example")
    }


def test_an_unchanged_file_is_not_loaded_again(folder):
    sec = Sec({320: {}})
    assert sec.update(folder)[0] is False
    assert [r.url.path for r in sec.asked] == [build.FACTS]
    assert FundamentalsService(str(folder)).get("AAPL", "2026-08-06")["latest"]["revenue"] == 150


@pytest.mark.parametrize("what", ["no contact", "status", "broken", "shrunk"])
def test_a_bad_load_keeps_the_old_table(folder, what):
    before = (folder / "facts.parquet").read_bytes()
    sec = Sec({320: company()}, time="Sat, 26 Dec 2026 05:13:10 GMT")
    if what == "status":
        sec.status = 503
    if what == "broken":
        sec.body = sec.body[: len(sec.body) // 2]
    with pytest.raises(build.Refused):  # "shrunk": one company where there were two
        if what == "no contact":
            build.update("", str(folder), transport=httpx.MockTransport(sec))
        sec.update(folder)
    assert (folder / "facts.parquet").read_bytes() == before
    assert sorted(p.name for p in folder.iterdir()) == ["facts.parquet", "index.json"]


# ---- the service, its route, the algos' client and the simulator


def test_symbols_as_ib_and_the_sec_write_them(folder):
    service = FundamentalsService(str(folder))
    for symbol in ("BRK B", "BRK.B", "BRK-A"):
        got = service.get(symbol, "2026-08-06")
        assert (got["symbol"], got["company"], got["cik"]) == (symbol, "Berkshire", 7)


def test_a_rebuilt_table_is_read_without_a_restart(folder):
    service = FundamentalsService(str(folder))
    assert service.get("AAPL", "2026-08-06")["balance"]["assets"] == 1005
    facts = company()
    facts["us-gaap"]["Assets"]["units"]["USD"][5]["val"] = 77
    Sec({320: facts, 7: company()}, time="Sat, 26 Dec 2026 05:13:10 GMT").update(folder)
    assert service.get("AAPL", "2026-08-06")["balance"]["assets"] == 77


def test_what_cannot_be_answered(folder, tmp_path):
    service = FundamentalsService(str(folder))
    for symbol, day, error in (("NOPE", None, NotFoundError), ("SPY", None, NotFoundError),
                               ("AAPL", "2020-01-01", NotFoundError), ("AAPL", "soon", BadRequestError)):  # fmt: skip
        with pytest.raises(error):
            service.get(symbol, day)
    with pytest.raises(NotFoundError, match="a fund"):  # listed, but nothing in the SEC's file
        service.get("SPY")
    with pytest.raises(NotFoundError, match="python -m backtest fundamentals"):
        FundamentalsService(str(tmp_path / "empty")).get("AAPL")


def test_the_route(folder, monkeypatch):
    from main import app

    monkeypatch.setattr(service_module.fundamentals_service, "folder", str(folder))
    http = TestClient(app, base_url="http://localhost")  # no lifespan: no IB
    got = http.get("/fundamentals/aapl", params={"as_of": "2026-05-06", "quarters": 2}).json()[
        "data"
    ]
    assert (got["symbol"], got["quarter_end"], len(got["quarters"])) == ("AAPL", "2026-03-31", 2)
    assert http.get("/fundamentals/").json()["data"]["companies"] == 2
    assert http.get("/fundamentals/SPY").status_code == 404
    assert http.get("/fundamentals/AAPL", params={"as_of": "x"}).status_code == 400
    assert http.get("/fundamentals/AAPL", params={"quarters": 0}).status_code == 422


def test_the_algos_client(broker, monkeypatch):
    from utils import BackendClient

    def answer(request):
        if request.url.path == "/fundamentals/AAPL":
            return httpx.Response(
                200, json={"success": True, "data": {"q": request.url.params["quarters"]}}
            )
        status = 404 if request.url.path == "/fundamentals/SPY" else 503
        return httpx.Response(status, json={"success": False, "detail": "no"})

    said = []
    client = BackendClient(log=said.append)
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://test")

    async def run():
        got = [await client.fundamentals(s) for s in ("AAPL", "SPY")]
        quiet = list(said)
        down = await client.fundamentals("MSFT")
        await client.aclose()
        return got, quiet, down

    got, quiet, down = asyncio.run(run())
    assert got == [{"q": "4"}, None] and quiet == [], "a fund without figures isn't a failure"
    assert down is None and said


def test_the_simulator_never_shows_a_later_report(folder, monkeypatch):
    from datetime import datetime

    from backtest.sim.server import ApiError, SimBackend

    from app.core.market_calendar import NY

    monkeypatch.setattr(service_module.fundamentals_service, "folder", str(folder))
    sim = SimBackend.__new__(SimBackend)

    def ask(symbol, **params):
        now = datetime(2026, 8, 5, 15, 0, tzinfo=NY).timestamp()  # the day the last report is filed
        return sim._company(
            service_module.fundamentals_service.get, symbol, params, now, "quarters"
        )

    assert ask("aapl")["quarter_end"] == "2026-03-31"
    assert ask("AAPL", as_of="2026-12-01")["as_of"] == "2026-08-05"
    assert ask("AAPL", as_of="2025-09-01", quarters="1")["quarter_end"] == "2025-06-30"
    with pytest.raises(ApiError) as e:
        ask("SPY")
    assert e.value.status == 404


def test_the_command(tmp_path, monkeypatch, capsys):
    from backtest import __main__ as cli

    asked = {}

    def update(contact, force=False):
        asked.update(contact=contact, force=force)
        raise build.Refused("the SEC answered 503")

    monkeypatch.setenv("SEC_USER_AGENT", "A Name a@b.example")
    monkeypatch.setattr(build, "update", update)
    monkeypatch.setattr("sys.argv", ["backtest", "fundamentals", "--force"])
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert asked == {"contact": "A Name a@b.example", "force": True}
    assert "answered 503" in str(stop.value) and "the table is as it was" in str(stop.value)
    assert "a@b.example" not in str(stop.value)
    monkeypatch.setattr(build, "update", lambda contact, force=False: True)
    cli.main()  # a good run ends quietly


def test_the_build_writes_in_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "BLOCK", 10)  # a company has more rows than this
    Sec({320: company(), 7: company()}).update(tmp_path)
    service = FundamentalsService(str(tmp_path))
    assert [service.get(s, "2026-08-06")["latest"]["revenue"] for s in ("AAPL", "BRK-B")] == [
        150,
        150,
    ]


def test_the_list_of_symbols_must_come_too(tmp_path):
    sec = Sec({320: company()})
    down = httpx.MockTransport(
        lambda r: sec(r) if r.url.path == build.FACTS else httpx.Response(500)
    )
    with pytest.raises(build.Refused, match="list of symbols"):
        build.update("A Name a@b.example", str(tmp_path), transport=down)
