"""Top trade rate's own books: recorded apart from the Book Recorder's sample,
and never from a backtest."""

import asyncio
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
import top_trade_rate_algo as ttr
from backtest import book
from backtest.sim import runner

from app.core.market_calendar import NY
from app.services.algos.algo_service import ALGOS

NOW = datetime(2026, 11, 25, 10, 0, 1, tzinfo=NY)
BOOK = {
    "bids": [{"price": 10.0, "size": 300}, {"price": 10.0, "size": 200}],
    "asks": [{"price": 10.02, "size": 100}],
}


@pytest.fixture
def folders(tmp_path, monkeypatch):
    monkeypatch.setattr(book, "TTR_BOOK_DIR", str(tmp_path / "book_ttr"))
    monkeypatch.setattr(book, "BOOK_DIR", str(tmp_path / "book"))
    monkeypatch.setattr(ttr, "now_ny", lambda: NOW)
    return tmp_path


@pytest.mark.parametrize("on", [True, False])
def test_books_go_to_their_own_folder_and_only_when_on(folders, monkeypatch, on):
    monkeypatch.setattr(ttr, "RECORD_BOOKS", on)
    algo = ttr.TopTradeRateAlgo()
    algo._record_book("ABC", BOOK, 0.66)
    asyncio.run(algo.close())
    rows = book.read(NOW.date(), "ABC", str(folders / "book_ttr"))
    assert not (folders / "book").exists()
    if on:
        assert [(r.bid, r.ask, r.imbalance, r.bids) for r in rows] == [
            (10.0, 10.02, 0.66, [(10.0, 500.0)])
        ]
    else:
        assert rows == []


def test_the_recorders_folder_stays_separate():
    assert book.TTR_BOOK_DIR != book.BOOK_DIR
    assert Path(book.TTR_BOOK_DIR).parent == Path(book.BOOK_DIR).parent  # git-ignored with it


def test_the_dashboard_start_turns_it_on():
    env = next(a for a in ALGOS if a["key"] == "top_trade_rate")["run_env"]
    code = "import top_trade_rate_algo as t; print(t.RECORD_BOOKS)"
    root = Path(__file__).resolve().parents[2]
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root / "algo", env={"PATH": "/usr/bin:/bin", **env}, capture_output=True, text=True,
    )  # fmt: skip
    assert out.stdout.strip() == "True", out.stderr


def test_a_backtest_never_records(tmp_path, monkeypatch):
    seen = []

    class Probe(ttr.TopTradeRateAlgo):
        async def run(self):
            seen.append(ttr.RECORD_BOOKS)

    monkeypatch.setattr(ttr, "TopTradeRateAlgo", Probe)
    monkeypatch.setattr(ttr, "RECORD_BOOKS", True)  # as the pinned environment sets it
    start = NOW.timestamp()
    for overrides in ({}, {"RECORD_BOOKS": True}):
        result = runner.run_window(
            {"algo": "top_trade_rate", "data_dir": str(tmp_path), "start": start,
             "end": start + 5, "overrides": overrides}
        )  # fmt: skip
        assert result["error"] is None
    assert seen == [False, False] and ttr.RECORD_BOOKS is True  # restored afterwards
