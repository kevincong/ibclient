"""Generic IB scanner access: ``/watchlist/scan/{code}`` and ``/watchlist/scan-codes``."""

from types import SimpleNamespace

import pytest
from eventkit import Event
from ib_async.objects import ScanDataList

from app.core.ib import ib_connection as ibc
from app.services.market import watchlist_service as ws
from tests.conftest import api_request

XML = """<ScanParameterResponse><ScanTypeList>
<ScanType><displayName>Top Close-to-Open % Gainers</displayName><scanCode>HIGH_OPEN_GAP</scanCode>
<instruments>STK,STOCK.NA</instruments></ScanType>
<ScanType><displayName>Bond thing</displayName><scanCode>BOND_X</scanCode><instruments>BOND</instruments></ScanType>
<ScanType><displayName>5min Volume vs Average Volume Desc</displayName>
<scanCode>SCAN_stVolumeVsAvg5min_DESC</scanCode><instruments>STK</instruments></ScanType>
</ScanTypeList></ScanParameterResponse>"""


def _row(symbol):
    return SimpleNamespace(contractDetails=SimpleNamespace(contract=SimpleNamespace(symbol=symbol)))


class FakeIB:
    def __init__(self):
        self.calls, self.param_calls, self.says = [], 0, []
        self.errorEvent = Event("errorEvent")  # not a real IB's: that one listens to it itself

    async def reqScannerDataAsync(self, sub, options, filters):
        self.calls.append((sub, {t.tag: t.value for t in filters}))
        for error in self.says:  # as ib_async: the error is an event, the answer an empty list
            self.errorEvent.emit(*error, None)
        rows = [] if self.says else [_row("DELL"), _row("SNDK"), _row("DELL")]
        answer = ScanDataList(rows)
        answer.reqId = 7
        return answer

    async def reqScannerParametersAsync(self):
        self.param_calls += 1
        return XML


def _fake(monkeypatch):
    ib = FakeIB()
    monkeypatch.setattr(ibc.ib_connection, "get_ib", lambda: ib)
    monkeypatch.setattr(ws.watchlist_service, "_scan_codes", None)
    return ib


def test_scan_passes_code_location_and_filters_to_ib(monkeypatch):
    ib = _fake(monkeypatch)
    body = api_request(
        "GET",
        "/watchlist/scan/SCAN_stVolumeVsAvg5min_DESC?limit=10&price_above=5"
        "&avg_volume_above=1000000&market_cap_above_m=1000&filter=changePercAbove=3",
    ).json()
    assert body["success"] and body["data"]["symbols"] == ["DELL", "SNDK"]  # de-duplicated
    sub, filters = ib.calls[0]
    assert sub.scanCode == "SCAN_stVolumeVsAvg5min_DESC"  # case kept: IB codes are case-sensitive
    assert (sub.locationCode, sub.numberOfRows, sub.instrument) == ("STK.US.MAJOR", 10, "STK")
    assert filters == {
        "changePercAbove": "3",
        "priceAbove": "5",
        "avgVolumeAbove": "1000000",
        "marketCapAbove1e6": "1000",
    }


def test_scan_rejects_bad_input_before_asking_ib(monkeypatch):
    ib = _fake(monkeypatch)
    for url in (
        "/watchlist/scan/DROP;TABLE",
        "/watchlist/scan/HIGH_OPEN_GAP?location=STK.EU",
        "/watchlist/scan/HIGH_OPEN_GAP?filter=priceAbove",
        "/watchlist/scan/HIGH_OPEN_GAP?filter=price%20Above=5",
    ):
        assert api_request("GET", url).status_code == 400, url
    assert api_request("GET", "/watchlist/scan/HIGH_OPEN_GAP?limit=51").status_code == 422
    assert ib.calls == []


NOT_ALLOWED = "Historical Market Data Service error message:Scan HIGH_OPEN_GAP is not allowed"


def test_a_scan_ib_refuses_is_an_error_not_an_empty_answer(monkeypatch):
    """12-27: IB allowed the earnings scan at 23:54 and no longer at 00:55; the route said "none"."""
    ib = _fake(monkeypatch)
    ib.says = [(7, 162, NOT_ALLOWED), (7, 365, "No scanner subscription found for ticker id:7")]
    r = api_request("GET", "/watchlist/scan/HIGH_OPEN_GAP")
    assert r.status_code == 503 and "is not allowed" in r.json()["detail"]
    ib.says = []
    assert api_request("GET", "/watchlist/scan/HIGH_OPEN_GAP").json()["data"]["symbols"]
    assert len(ib.errorEvent) == 0  # nobody left listening


@pytest.mark.parametrize(
    "said",
    [
        (7, 165, "Historical Market Data Service query message:no items retrieved"),
        (7, 492, "Additional market data subscription is needed to show all scanner results"),
        (7, 2104, "Market data farm connection is OK"),
        (7, 162, "Historical Market Data Service error message:API scanner subscription cancelled: 7"),
        (8, 162, "Historical Market Data Service error message:HMDS query returned no data"),
    ],
)  # fmt: skip
def test_a_scan_that_found_nothing_stays_an_empty_answer(monkeypatch, said):
    ib = _fake(monkeypatch)
    ib.says = [said]
    r = api_request("GET", "/watchlist/scan/HIGH_OPEN_GAP")
    assert r.status_code == 200 and r.json()["data"]["symbols"] == []


def test_scan_codes_lists_stock_scans_and_is_cached(monkeypatch):
    ib = _fake(monkeypatch)
    for _ in range(2):
        body = api_request("GET", "/watchlist/scan-codes").json()
        assert body["data"]["codes"] == [
            {"code": "HIGH_OPEN_GAP", "name": "Top Close-to-Open % Gainers"},
            {"code": "SCAN_stVolumeVsAvg5min_DESC", "name": "5min Volume vs Average Volume Desc"},
        ]
    assert ib.param_calls == 1


def test_named_scanners_still_work(monkeypatch):
    ib = _fake(monkeypatch)
    body = api_request("GET", "/watchlist/top-trade-rate?limit=5").json()
    assert body["data"]["symbols"] == ["DELL", "SNDK"]
    assert ib.calls[0][0].scanCode == "TOP_TRADE_RATE" and ib.calls[0][1] == {}
