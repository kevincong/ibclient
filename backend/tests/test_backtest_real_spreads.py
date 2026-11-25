"""Real bid/ask bars in a data folder replace the simulator's modelled spread."""

from datetime import datetime, timedelta

import httpx
import pytest
from backtest import fetch
from backtest.data import DataStore
from backtest.synth import MarketSim, SimParams

from app.core.market_calendar import NY

OPEN = datetime(2026, 11, 13, 9, 30, tzinfo=NY)


def row(minute, o, h, low, c, volume=50_000):
    return {"date": str(OPEN + timedelta(minutes=minute)), "open": o, "high": h, "low": low,
            "close": c, "volume": volume}  # fmt: skip


def bars(n, price=50.0):
    return [row(m, price, price + 0.05, price - 0.05, price + 0.01 * (m % 3)) for m in range(n)]


def quotes(n, spread, price=50.0):
    return [row(m, price, price + spread, price, price + spread, -1) for m in range(n)]


def store_with(tmp_path, spread=None, minutes=30):
    store = DataStore(str(tmp_path))
    store.save("XYZ", bars(30))
    if spread is not None:
        store.save("XYZ", quotes(minutes, spread), "1min_bidask")
    return store


def day(store, **params):
    return MarketSim(store, SimParams(**params)).series("XYZ", OPEN.timestamp())


def mean_spread(s, start=0, end=1800):
    return sum(a - b for a, b in zip(s.ask[start:end], s.bid[start:end], strict=True)) / (
        end - start
    )


@pytest.mark.parametrize("spread", [0.01, 0.013, 0.24])
def test_the_quote_averages_the_real_spread(tmp_path, spread):
    s = day(store_with(tmp_path, spread))
    assert mean_spread(s) == pytest.approx(spread, rel=0.1)
    widths = {round((a - b) / 0.01) for a, b in zip(s.ask, s.bid, strict=True)}
    assert widths <= {int(spread / 0.01 + 1e-9), int(spread / 0.01 + 1e-9) + 1}  # whole ticks


def test_a_spread_under_a_tick_is_one_tick(tmp_path):
    assert mean_spread(day(store_with(tmp_path, 0.004))) == pytest.approx(0.01)


def test_stress_adds_to_the_real_spread(tmp_path):
    s = day(store_with(tmp_path, 0.10), spread_bps=10.0)  # 10 bp of $50 = 5 cents
    assert mean_spread(s) == pytest.approx(0.15, rel=0.05)


def test_minutes_without_quotes_and_folders_without_them_use_the_model(tmp_path):
    model = day(store_with(tmp_path / "a"))
    half = day(store_with(tmp_path / "b", 0.24, minutes=15))
    assert half.px == model.px and half.vol == model.vol  # same prices either way
    assert half.ask[900:] != [] and half.ask[960:] == model.ask[960:]
    assert mean_spread(half, 0, 900) == pytest.approx(0.24, rel=0.1)
    off = day(store_with(tmp_path / "c", 0.24), real_spreads=0)
    assert (off.bid, off.ask) == (model.bid, model.ask)


def test_quotes_follow_the_bars_split_scale(tmp_path):
    store = store_with(tmp_path, 0.24)
    store.write_json({"XYZ": [["2026-12-01", 0.1]]}, "splits.json")  # traded at $5
    s = day(store)
    assert s.px[0] == pytest.approx(5.0, abs=0.02)
    assert mean_spread(s) == pytest.approx(0.024, rel=0.1)


def test_fetch_saves_the_same_pages_of_quotes(tmp_path):
    calls = []

    def handler(request):
        params = dict(request.url.params)
        calls.append(params)
        if not request.url.path.startswith("/market/history/"):
            return httpx.Response(404, json={"success": False, "detail": "no"})
        return httpx.Response(
            200, json={"success": True, "data": quotes(3, 0.02) if "quotes" in params else bars(3)}
        )

    for wanted in (False, True):
        calls.clear()
        store = DataStore(str(tmp_path / str(wanted)))
        fetch.fetch(
            store, "http://backend", ["XYZ"], days=10, quotes=wanted, ext_hours=True,
            say=lambda *_: None, transport=httpx.MockTransport(handler),
        )  # fmt: skip
        asked = [c for c in calls if "quotes" in c]
        assert len(asked) == (2 if wanted else 0)
        assert len(store.bars("XYZ", "1min_bidask")) == (3 if wanted else 0)
        if wanted:
            plain = [c for c in calls if "bar_size" in c and "quotes" not in c]
            assert [{**p, "quotes": "true"} for p in plain] == asked
    assert store.symbols() == ["XYZ"]
