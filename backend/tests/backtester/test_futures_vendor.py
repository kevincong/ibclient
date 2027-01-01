"""backtest/sources/futures_vendor.py (the vendor's files to a series) and futures_sim.py (known answers)."""

import csv
import io
import os
from compression import zstd
from datetime import date

import httpx
import pytest
from backtest import columnar
from backtest.daily import futures_sim as sim
from backtest.sources import futures_vendor as fv

from app.core.market import futures as fut

ES = fut.Market("MES", "ES", "CME", "ES", "equity", "cash", "HMUZ", 5, "expiry", "ES", True)


def test_outright_keeps_single_contracts_of_the_asked_roots():
    assert fv.outright("ESM0", ["ES", "6E"]) == "ES"
    assert fv.outright("6EZ6", ["ES", "6E"]) == "6E"
    assert fv.outright("ESM0-ESU0", ["ES"]) is None
    assert fv.outright("GCM0", ["ES"]) is None


def test_a_symbol_means_another_contract_ten_years_on():
    expiries = fv.merge_expiries(
        [
            ("ESM0", date(2010, 6, 18)),
            ("ESM0", date(2020, 6, 18)),
            ("ESM0", date(2020, 6, 19)),  # the date moved: the later sample wins
        ]
    )
    assert expiries == {"ESM0": [date(2010, 6, 18), date(2020, 6, 19)]}
    assert fv.expiry_of(expiries, "ESM0", date(2010, 6, 1)) == date(2010, 6, 18)
    assert fv.expiry_of(expiries, "ESM0", date(2015, 1, 1)) == date(2020, 6, 19)
    assert fv.expiry_of(expiries, "ESM0", date(2021, 1, 1)) is None


def _stat(symbol, ref, at, price, kind="3"):
    return {"stat_type": kind, "symbol": symbol, "ts_ref": ref, "ts_event": at, "price": price}


def test_the_last_settlement_published_for_a_day_counts():
    rows = [
        _stat("ESH7", "2027-01-04T00", "2027-01-04T21:00", "101"),
        _stat("ESH7", "2027-01-04T00", "2027-01-04T23:00", "102"),
        _stat("ESH7", "2027-01-04T00", "2027-01-04T20:00", "100"),
        _stat("ESH7", "", "2027-01-04T23:30", "999"),  # no trading day
        _stat("ESH7", "2027-01-04T00", "2027-01-04T23:30", "7", kind="6"),
        _stat("ESH7-ESM7", "2027-01-04T00", "2027-01-04T23:30", "5"),
    ]
    assert fv.settlements(rows, ["ES"]) == {("ESH7", "2027-01-04"): 102.0}


def _bar(symbol, day, open_, close, volume=10):
    return {
        "symbol": symbol,
        "ts_event": day + "T00:00:00Z",
        "open": str(open_),
        "high": str(max(open_, close)),
        "low": str(min(open_, close)),
        "close": str(close),
        "volume": str(volume),
    }


def test_contract_bars_close_on_the_settlement_and_drop_weekends():
    expiries = {"ESH7": [date(2027, 3, 19)]}
    rows = [
        _bar("ESH7", "2027-01-03", 1, 1),  # Sunday
        _bar("ESH7", "2027-01-04", 100, 103),
        _bar("ESH7", "2027-01-05", 104, 105),
        _bar("ESZ9", "2027-01-04", 1, 1),  # no definition
    ]
    settle = {("ESH7", "2027-01-04"): 102.5, ("ESH7", "2027-01-06"): 108.0}
    chain, bars, unsettled = fv.contract_bars(rows, settle, expiries, "ES")
    assert [c.local_symbol for c in chain] == ["2027:ESH7"] and chain[0].month_code == "H"
    days = bars["2027:ESH7"]
    assert sorted(days) == ["2027-01-04", "2027-01-05", "2027-01-06"] and unsettled == 1
    assert days["2027-01-04"]["open"] == 100 and days["2027-01-04"]["close"] == 102.5
    assert days["2027-01-05"]["close"] == 105  # no settlement: the bar's close
    assert days["2027-01-06"] == {"open": 108, "high": 108, "low": 108, "close": 108, "volume": 0}


def _zst(path, rows):
    text = io.StringIO()
    w = csv.DictWriter(text, list(rows[0]))
    w.writeheader()
    w.writerows(rows)
    with zstd.open(path, "wt", newline="") as f:
        f.write(text.getvalue())


def test_series_is_built_from_the_vendor_files(tmp_path):
    folder = str(tmp_path)
    days = ["2027-03-11", "2027-03-12", "2027-03-15"]  # ESH7 rolls on 03-12
    bars = [_bar("ESH7", d, 100, 100) for d in days] + [_bar("ESM7", d, 110, 110) for d in days]
    _zst(os.path.join(folder, "ohlcv-1d.csv.zst"), [*bars, _bar("ESU7", days[0], 120, 120)])
    _zst(
        os.path.join(folder, "statistics.csv.zst"),
        [_stat("ESH7", d + "T00", d + "T21", "100") for d in days],
    )
    columnar.write_rows(
        os.path.join(folder, "definition.csv"),
        ["symbol", "expiry"],
        [
            {"symbol": "ESH7", "expiry": "2027-03-19"},
            {"symbol": "ESM7", "expiry": "2027-06-18"},
            {"symbol": "ESU7", "expiry": "2027-09-17"},
        ],
    )
    out, by_contract, unsettled = fv.series([ES], folder)["MES"]
    assert [r["contract"] for r in out.rows] == ["2027:ESM7", "2027:ESM7"]
    assert unsettled == 4 and set(by_contract) == {"2027:ESH7", "2027:ESM7", "2027:ESU7"}
    assert columnar.exists(os.path.join(folder, "settle.csv"))  # read from here next time
    os.remove(os.path.join(folder, "statistics.csv.zst"))
    assert fv.load_settlements(["ES"], folder)[("ESH7", "2027-03-11")] == 100.0


class Vendor:
    def __init__(self, price="1.5"):
        self.price, self.asked = price, []

    def handler(self, request):
        path = request.url.path.rsplit("/", 1)[1]
        form = dict(httpx.QueryParams(request.content.decode()))
        self.asked.append((path, form["schema"], form["start"]))
        if path == "metadata.get_cost":
            return httpx.Response(200, text=self.price)
        if form["schema"] == "definition":
            text = "raw_symbol,instrument_class,expiration\nESH7,F,2027-03-19T13:30Z\n"
            return httpx.Response(200, text=text + "ESH7-ESM7,S,2027-03-19T13:30Z\n")
        return httpx.Response(200, content=zstd.compress(b"a\n1\n"))

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def test_download_quotes_first_samples_definitions_monthly_and_keeps_files(tmp_path):
    vendor = Vendor()
    fv.download(vendor.client(), ["ES"], date(2010, 9, 1), str(tmp_path), say=lambda *_: None)
    defs = [a[2] for a in vendor.asked if a[:2] == ("timeseries.get_range", "definition")]
    assert defs == ["2010-06-07", "2010-07-01", "2010-08-02"]
    paid = [a[0] for a in vendor.asked].index("timeseries.get_range")
    assert paid == 5 and all(a[0] == "metadata.get_cost" for a in vendor.asked[:paid])  # 2 + 3
    assert fv.load_expiries(str(tmp_path)) == {"ESH7": [date(2027, 3, 19)]}
    vendor.asked.clear()
    fv.download(vendor.client(), ["ES"], date(2010, 9, 1), str(tmp_path), say=lambda *_: None)
    assert vendor.asked == []


def test_nothing_is_bought_when_everything_together_is_over_the_limit(tmp_path):
    vendor = Vendor(price="6")  # no file over 25 alone: 6 + 6 + 3 months x 6 = 30
    with pytest.raises(SystemExit, match="over --max-usd"):
        fv.download(vendor.client(), ["ES"], date(2010, 9, 1), str(tmp_path), say=lambda *_: None)
    assert {a[0] for a in vendor.asked} == {"metadata.get_cost"}


@pytest.mark.parametrize("with_request_file", [True, False])
def test_another_market_is_refused_beside_files_bought_without_it(tmp_path, with_request_file):
    vendor, folder, said = Vendor(), str(tmp_path), []
    fv.download(vendor.client(), ["ES"], date(2010, 9, 1), folder, say=said.append)
    if not with_request_file:  # a folder bought before the file existed
        os.remove(os.path.join(folder, "request.json"))
    vendor.asked.clear()
    with pytest.raises(SystemExit, match="holds ES, not GC"):
        fv.download(vendor.client(), ["ES", "GC"], date(2010, 9, 1), folder, say=said.append)
    assert vendor.asked == []


def test_a_market_the_settlements_lack_is_read_from_the_statistics(tmp_path):
    folder = str(tmp_path)
    at = ("2027-01-04T00", "2027-01-04T21")
    _zst(
        os.path.join(folder, "statistics.csv.zst"),
        [_stat("ESH7", *at, "100"), _stat("GCG7", *at, "2000")],
    )
    assert list(fv.load_settlements(["ES"], folder)) == [("ESH7", "2027-01-04")]
    assert fv.load_settlements(["GC"], folder)[("GCG7", "2027-01-04")] == 2000.0
    assert fv.load_settlements(["ES"], folder)[("ESH7", "2027-01-04")] == 100.0


def test_two_markets_share_the_risk_and_one_may_be_shut_for_a_day():
    a = _series([100, 101, 100, 104, 106], opens=[100, 101, 100, 102, 104])
    b = [r for r in a if r["date"] != "2027-01-04"]
    other = sim.Traded("Y", multiplier=10.0, slip=2.0)
    out = sim.simulate(
        [M, other], {"X": a, "Y": b}, {"X": {}, "Y": {}}, lambda h: 1.0, _size(n=2, idm=40.0)
    )
    alone = sim.simulate([M], {"X": a}, {"X": {}}, lambda h: 1.0, _size(idm=40.0))
    assert abs(out.positions["X"]) < abs(alone.positions["X"])  # half the risk each
    assert out.days == ["2027-01-04", "2027-01-05"]  # Y is shut on the first: X still counts
    assert sum(out.by_market.values()) == pytest.approx(sum(out.pnl))


def test_api_key_comes_from_the_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABENTO_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("DATABENTO_API_KEY=db-abc\n")
    assert fv.api_key(str(env)) == "db-abc"
    env.write_text("DATABENTO_API_KEY=\n")
    with pytest.raises(SystemExit):
        fv.api_key(str(env))


# --- the simulator: every number by hand ---


def _series(closes, opens=None, contracts=None, adj=None):
    n = len(closes)
    opens, contracts = opens or closes, contracts or ["A"] * n
    return [
        {
            "date": f"2027-01-{i + 1:02d}",
            "contract": contracts[i],
            "open": opens[i],
            "close": closes[i],
            "adj_close": (adj or closes)[i],
        }
        for i in range(n)
    ]


def _size(**kw):
    base = dict(capital=1_000.0, n=1, warmup=3, vol_days=2, fee=1.0, vol_cap=1e9)
    return sim.Sizing(**{**base, **kw})


M = sim.Traded("X", multiplier=10.0, slip=2.0)


def test_a_decision_fills_at_the_next_open_and_pays_its_costs():
    # closes 100, 101, 100: sigma = sd(+1, -1) = 1.41421; forecast 1 ->
    # 1 x 1000 x 0.1 x 1 / (1 x 10 x 1.41421 x 15.875) = 0.445 contracts x idm 4 = 1.78 -> 2
    rows = _series([100, 101, 100, 104, 106], opens=[100, 101, 100, 102, 104])
    out = sim.simulate([M], {"X": rows}, {"X": {}}, lambda h: 1.0, _size(idm=4.0))
    assert out.days == ["2027-01-04", "2027-01-05"]
    # day 4: 2 contracts bought at 102, marked 104: 2 x 2 x 10 - 2 x 3
    assert out.pnl[0] == pytest.approx(34.0)
    assert out.by_market["X"] == pytest.approx(sum(out.pnl)) and out.held["X"] == 2


def test_a_roll_closes_the_old_contract_and_opens_the_new_one():
    rows = _series(
        [100, 101, 100, 104, 210],
        opens=[100, 101, 100, 102, 208],
        contracts=["A", "A", "A", "A", "B"],
        adj=[100, 101, 100, 104, 106],
    )
    bars = {"X": {"A": {"2027-01-05": {"open": 105.0}}}}
    out = sim.simulate([M], {"X": rows}, bars, lambda h: 1.0, _size(idm=4.0))
    # day 5: the old 2 go 104 -> 105 (+20), the new contracts 208 -> 210, costs on both legs
    held = 2
    new = round(1 * 1000 * 0.1 * 4 / (10 * _sd([101, 100, 104]) * 252**0.5))
    want = held * 1 * 10 + new * 2 * 10 - (held + new) * 3
    assert out.pnl[1] == pytest.approx(want)


def _sd(closes):
    a, b = closes[1] - closes[0], closes[2] - closes[1]
    return abs(a - b) / 2**0.5


def test_small_changes_are_left_alone_and_the_vol_cap_scales_the_book():
    rows = _series([100, 101, 100, 101, 100, 101])
    steady = sim.simulate([M], {"X": rows}, {"X": {}}, lambda h: 1.0, _size(idm=1.5))
    assert steady.trades == 0  # 0.67 contracts wanted: under the 0.75 buffer
    capped = sim.simulate([M], {"X": rows}, {"X": {}}, lambda h: 1.0, _size(idm=40.0, vol_cap=1e-6))
    assert capped.trades == 0 and sum(capped.pnl) == 0


def test_a_short_earns_from_a_fall_and_a_flat_series_trades_nothing():
    rows = _series([100, 101, 100, 90], opens=[100, 101, 100, 100])
    out = sim.simulate([M], {"X": rows}, {"X": {}}, lambda h: -1.0, _size(idm=4.0))
    assert out.pnl == [pytest.approx(2 * 10 * 10 - 6)]
    flat = _series([100] * 6)
    assert sim.simulate([M], {"X": flat}, {"X": {}}, lambda h: 1.0, _size()).days == []


def test_newey_west_t():
    assert sim.newey_west_t([1.0, 2.0]) == 0.0
    assert sim.newey_west_t([1.0] * 20) == 0.0
    x = [1.0, 3.0] * 10
    mean_over_se = 2.0 / (1.0 / 20) ** 0.5
    assert sim.newey_west_t(x, lags=0) == pytest.approx(mean_over_se)
    assert sim.newey_west_t(x, lags=1) > mean_over_se  # alternating days: less noise in the mean


def test_a_contract_listed_with_two_year_digits_is_kept():
    # NGN25 was listed while NGN5 (2015) still traded; dropping it left no July 2025 contract
    assert fv.outright("NGN25", ("NG",)) == "NG"
    day = {"open": "3", "high": "3", "low": "3", "close": "3", "volume": "9"}
    rows = [{"symbol": "NGN25", "ts_event": "2025-05-01", **day}]
    chain, bars, _ = fv.contract_bars(rows, {}, {"NGN25": [date(2025, 6, 26)]}, "NG")
    assert [c.local_symbol for c in chain] == ["2025:NGN5"]
    assert chain[0].month_code == "N"
    assert list(bars["2025:NGN5"]) == ["2025-05-01"]


def test_one_bad_answer_does_not_lose_the_definitions_already_fetched(tmp_path, monkeypatch):
    monkeypatch.setattr(fv, "RETRY_SECONDS", 0)
    vendor, failed = Vendor(), []

    def flaky(request):
        form = dict(httpx.QueryParams(request.content.decode()))
        first_of_july = (form["schema"], form["start"]) == ("definition", "2010-07-01")
        if first_of_july and request.url.path.endswith("get_range") and len(failed) < 2:
            failed.append(1)
            if len(failed) == 1:
                raise httpx.ReadError("reset by peer", request=request)
            return httpx.Response(502, text="bad gateway")
        return vendor.handler(request)

    client = httpx.Client(transport=httpx.MockTransport(flaky))
    fv.download(client, ["ES"], date(2010, 9, 1), str(tmp_path), say=lambda *_: None)
    assert len(failed) == 2
    assert fv.load_expiries(str(tmp_path)) == {"ESH7": [date(2027, 3, 19)]}
