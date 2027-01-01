"""Order flow imbalance's own books: recorded to book_ofi/ when on, never in a backtest."""

import asyncio
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import order_flow_imbalance_algo as ofi
import pytest
from backtest import book
from backtest.sim import runner

from app.core.market_calendar import NY
from app.services.algos.algo_service import ALGOS

NOW = datetime(2026, 11, 30, 10, 0, 1, tzinfo=NY)
BOOK = {
    "bids": [{"price": 138.0, "size": 300}, {"price": 138.0, "size": 200}, {"price": 137.99, "size": 100}],
    "asks": [{"price": 138.02, "size": 100}],
}  # fmt: skip


@pytest.fixture
def folders(tmp_path, monkeypatch):
    monkeypatch.setattr(book, "OFI_BOOK_DIR", str(tmp_path / "book_ofi"))
    monkeypatch.setattr(book, "BOOK_DIR", str(tmp_path / "book"))
    monkeypatch.setattr(ofi, "now_ny", lambda: NOW)
    return tmp_path


def _algo(depth):
    algo = ofi.OrderFlowImbalanceAlgo()

    async def read(symbol, num_rows=5, quiet=False):
        return depth

    algo.backend.depth = read
    return algo


@pytest.mark.parametrize("on", [True, False])
def test_each_read_is_saved_to_its_own_folder_only_when_on(folders, monkeypatch, on):
    monkeypatch.setattr(ofi, "RECORD_BOOKS", on)
    algo = _algo(BOOK)
    read = asyncio.run(algo._read_book("SOXX"))
    asyncio.run(algo.close())
    assert read is not None and read.imbalance > 0
    rows = book.read(NOW.date(), "SOXX", str(folders / "book_ofi"))
    assert not (folders / "book").exists()
    if on:
        (row,) = rows
        assert (row.bid, row.ask, row.bids[0], row.asks) == (
            138.0,
            138.02,
            (138.0, 500.0),
            [(138.02, 100.0)],
        )
        assert row.imbalance == pytest.approx(read.imbalance, abs=1e-4)
    else:
        assert rows == []


def test_an_empty_book_records_nothing(folders, monkeypatch):
    monkeypatch.setattr(ofi, "RECORD_BOOKS", True)
    assert asyncio.run(_algo({"bids": [], "asks": []})._read_book("SOXX")) is None
    assert book.read(NOW.date(), "SOXX", str(folders / "book_ofi")) == []


def test_a_recording_failure_never_stops_the_read(folders, monkeypatch):
    monkeypatch.setattr(ofi, "RECORD_BOOKS", True)
    monkeypatch.setattr(book, "OFI_BOOK_DIR", "/dev/null/cannot")  # not a folder
    algo = _algo(BOOK)
    assert asyncio.run(algo._read_book("SOXX")) is not None
    assert asyncio.run(algo._read_book("SOXX")) is not None and algo._record_failed


def test_the_dashboard_start_turns_it_on():
    env = next(a for a in ALGOS if a["key"] == "order_flow_imbalance")["run_env"]
    code = "import order_flow_imbalance_algo as o; print(o.RECORD_BOOKS)"
    root = Path(__file__).resolve().parents[2]
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root / "algo", env={"PATH": "/usr/bin:/bin", **env}, capture_output=True, text=True,
    )  # fmt: skip
    assert out.stdout.strip() == "True", out.stderr


def test_a_backtest_never_records(tmp_path, monkeypatch):
    seen = []

    class Probe(ofi.OrderFlowImbalanceAlgo):
        async def run(self):
            seen.append(ofi.RECORD_BOOKS)

    monkeypatch.setattr(ofi, "OrderFlowImbalanceAlgo", Probe)
    monkeypatch.setattr(ofi, "RECORD_BOOKS", True)  # as the pinned environment sets it
    start = NOW.timestamp()
    result = runner.run_window(
        {"algo": "order_flow_imbalance", "data_dir": str(tmp_path), "start": start,
         "end": start + 5, "overrides": {"RULE": "book"}}
    )  # fmt: skip
    assert result["error"] is None
    assert seen == [False] and ofi.RECORD_BOOKS is True
