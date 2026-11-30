"""app/core/routing.py: the overnight venue setting, and the algos' order flags that use it."""

import pytest

from app.core import routing
from utils import market_hours


def test_venue_defaults_to_overnight_and_reads_env_or_dotenv(monkeypatch, tmp_path):
    monkeypatch.delenv("IB_OVERNIGHT_VENUE", raising=False)
    # the module finds the repo-root .env 3 folders above its own: here tmp/a/.env
    monkeypatch.setattr(routing, "Path", lambda *_: tmp_path / "a" / "b" / "c" / "d" / "x.py")
    assert routing._venue() == "OVERNIGHT"  # no .env
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / ".env").write_text("IB_PRICING=tiered\nIB_OVERNIGHT_VENUE = smart  # 12-06\n")
    assert routing._venue() == "SMART"
    monkeypatch.setenv("IB_OVERNIGHT_VENUE", "overnight")
    assert routing._venue() == "OVERNIGHT"  # the environment wins
    monkeypatch.setenv("IB_OVERNIGHT_VENUE", "ARCA")
    with pytest.raises(ValueError):
        routing._venue()


def test_order_flags_route_the_overnight_session_to_the_setting(monkeypatch):
    assert market_hours.order_flags("OVERNIGHT")["exchange"] == routing.OVERNIGHT_VENUE
    monkeypatch.setattr(market_hours, "OVERNIGHT_VENUE", "SMART")
    assert market_hours.order_flags("OVERNIGHT") == {
        "outside_rth": True,
        "tif": "DAY",
        "exchange": "SMART",
    }
    assert market_hours.order_flags("RTH")["exchange"] == "SMART"
