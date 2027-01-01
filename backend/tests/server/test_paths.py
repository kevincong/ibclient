"""app/core/paths.py, and that the code which may move takes its locations from it."""

import importlib.util
from pathlib import Path

import pytest

from app.core import paths

BACKEND = Path(__file__).resolve().parents[2]
REPO = BACKEND.parent
DATA = BACKEND / "backtest" / "data"


def test_the_folders():
    assert (paths.BACKEND, paths.REPO, paths.ALGO) == (BACKEND, REPO, BACKEND / "algo")
    assert (paths.ENV, paths.SERVER_LOGS) == (REPO / ".env", REPO / "logs")
    assert (paths.ALGO_LOGS, paths.DATA) == (BACKEND / "algo" / "logs", DATA)


@pytest.mark.parametrize(
    ("module", "name", "expected"),
    [
        ("app.core.orders.arrivals", "DIR", DATA / "arrivals"),
        ("app.core.ib.conn_events", "DIR", DATA / "ib_events"),
        ("app.core.orders.day_loss", "PATH", REPO / "logs" / "day_loss.json"),
        ("app.core.company.news_feed", "DIR", DATA / "news_feed"),
        ("app.core.orders.stop_fills", "DIR", DATA / "stopfills"),
        ("app.services.algos.agent_service", "JOURNAL", DATA / "agent_desk"),
        ("app.services.algos.algo_service", "ALGO_DIR", BACKEND / "algo"),
        ("app.services.algos.algo_service", "LOG_DIR", BACKEND / "algo" / "logs"),
        ("app.services.algos.algo_service", "REPO_ROOT", REPO),
        ("app.services.algos.algo_service", "DATA_DIR", DATA),
        ("app.services.company.earnings_service", "FOLDER", DATA / "earnings"),
        ("app.services.company.fundamentals_service", "FOLDER", DATA / "fundamentals"),
        ("app.services.company.news_analysis_service", "DIR", DATA / "news_escalation"),
        (
            "app.services.company.news_feed_service",
            "DECISIONS",
            BACKEND / "algo" / "logs" / "news_sentiment.decisions.jsonl",
        ),
        ("app.services.company.short_interest_service", "FOLDER", DATA / "short_interest"),
        ("backtest.recordings.ib_events", "DIR", DATA / "ib_events"),
        ("backtest.recordings.sysmem", "DIR", DATA / "sysmem"),
    ],
)
def test_each_location_is_where_it_was(module, name, expected, monkeypatch):
    # a test that ran before may have pointed it at a temporary folder: read it fresh
    loaded = importlib.import_module(module)
    spec = importlib.util.spec_from_file_location(f"{module}_fresh", loaded.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert Path(getattr(fresh, name)) == expected


def test_nothing_that_may_move_counts_folders_from_itself():
    stay = {
        "paths.py",
        "config.py",
        "algo_versions.py",
        "code_age.py",
    }  # stay at the top of app/core
    files = [
        *(BACKEND / "app" / "core").rglob("*.py"),
        *(BACKEND / "app" / "services").rglob("*.py"),
        BACKEND / "backtest" / "recordings" / "ib_events.py",
        BACKEND / "backtest" / "recordings" / "sysmem.py",
    ]
    assert [f.name for f in files if f.name not in stay and "__file__" in f.read_text()] == []
