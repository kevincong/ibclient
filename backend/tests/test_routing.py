"""app/core/routing.py: the overnight venue (IBKR discontinues OVERNIGHT on 2026-12-06, SMART
from then), the EARLY-session flag, and the algos' order flags that use them."""

from datetime import datetime

import pytest

from app.core import routing
from app.core.market_calendar import NY
from utils import market_hours


def ny(text):
    return datetime.fromisoformat(text).replace(tzinfo=NY)


def test_the_pinned_venue_reads_env_or_dotenv(monkeypatch, tmp_path):
    monkeypatch.delenv("IB_OVERNIGHT_VENUE", raising=False)
    # the module finds the repo-root .env 3 folders above its own: here tmp/a/.env
    monkeypatch.setattr(routing, "Path", lambda *_: tmp_path / "a" / "b" / "c" / "d" / "x.py")
    assert routing._venue() is None  # nothing pinned: follow the cutover
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / ".env").write_text("IB_PRICING=tiered\nIB_OVERNIGHT_VENUE = smart  # 12-06\n")
    assert routing._venue() == "SMART"
    monkeypatch.setenv("IB_OVERNIGHT_VENUE", "overnight")
    assert routing._venue() == "OVERNIGHT"  # the environment wins
    monkeypatch.setenv("IB_OVERNIGHT_VENUE", "ARCA")
    with pytest.raises(ValueError):
        routing._venue()


def test_overnight_goes_to_smart_from_the_cutover(monkeypatch):
    """IBKR rejects any order sent to OVERNIGHT from 2026-12-06 (TWS 10.53 release notes)."""
    monkeypatch.setattr(routing, "PINNED_VENUE", None)
    assert routing.overnight_venue(ny("2026-12-04 19:59")) == "OVERNIGHT"  # Friday's last night
    assert routing.overnight_venue(ny("2026-12-03 23:00")) == "OVERNIGHT"
    assert routing.overnight_venue(ny("2026-12-06 20:00")) == "SMART"  # Sunday night on
    assert routing.overnight_venue(ny("2026-12-08 02:00")) == "SMART"
    monkeypatch.setattr(routing, "PINNED_VENUE", "OVERNIGHT")  # pinned either way
    assert routing.overnight_venue(ny("2026-12-08 02:00")) == "OVERNIGHT"


@pytest.mark.parametrize(
    "when, exchange, outside_rth, early",
    [
        ("2026-12-07 20:30", "SMART", True, True),  # the exchanges' pause: EARLY only
        ("2026-12-06 20:00", "SMART", True, True),  # Sunday's first overnight hour
        ("2026-12-07 21:00", "SMART", True, False),  # exchanges open again
        ("2026-12-08 02:00", "SMART", True, False),
        ("2026-12-07 19:30", "SMART", True, False),  # extended hours, not overnight
        ("2026-12-03 20:30", "SMART", True, False),  # before the cutover: OVERNIGHT trades it
        ("2026-12-07 20:30", "OVERNIGHT", True, False),  # a pinned OVERNIGHT order
        ("2026-12-07 20:30", "SMART", False, False),
    ],
)
def test_include_early_only_in_the_pause_hour_from_the_cutover(
    monkeypatch, when, exchange, outside_rth, early
):
    monkeypatch.setattr(routing, "EARLY_ENABLED", True)
    assert routing.include_early(exchange, outside_rth, ny(when)) is early


def test_include_early_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(routing, "EARLY_ENABLED", False)
    assert not routing.include_early("SMART", True, ny("2026-12-07 20:30"))


def test_algo_order_flags_follow_the_clock(monkeypatch):
    """A running algo switches at the cutover without a restart."""
    monkeypatch.setattr(routing, "PINNED_VENUE", None)
    monkeypatch.setattr(market_hours, "now_ny", lambda: ny("2026-12-04 02:00"))
    assert market_hours.order_flags("OVERNIGHT")["exchange"] == "OVERNIGHT"
    monkeypatch.setattr(market_hours, "now_ny", lambda: ny("2026-12-07 02:00"))
    assert market_hours.order_flags("OVERNIGHT") == {
        "outside_rth": True,
        "tif": "DAY",
        "exchange": "SMART",
    }
    assert market_hours.order_flags("RTH")["exchange"] == "SMART"
    assert market_hours.order_flags("EXT") == {
        "outside_rth": True,
        "tif": "DAY",
        "exchange": "SMART",
    }
