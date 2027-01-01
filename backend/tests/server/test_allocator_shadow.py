"""The allocator's shadow record: each day's file keeps, beside the sizes given, what each algo would have
been given with both parts switched on, without changing what a day's result counts as."""

import json
from pathlib import Path

import pytest

from app.services.algos.allocator_service import allocator_service as service
from tests.server.test_allocator import STATE, ask, market  # noqa: F401  (VIX 14, CALM, before Wednesday 12-23)


def test_switched_off_it_gives_the_usual_size_and_records_what_it_would_give(market):  # noqa: F811
    assert ask("rsi_pullback") == {"size": 1.0, "why": "the usual size"}
    assert ask("orb")["size"] == 1.0
    kept = json.loads((service.folder / "2026-12-23.json").read_text())
    assert kept["sizes"] == {"rsi_pullback": 1.0, "orb": 1.0}
    assert kept["would"] == {"rsi_pullback": 0.5, "orb": 1.0}  # CALM: rsi halves, orb ignores it


def test_the_shadow_record_doesnt_change_what_a_day_counts_as(market):  # noqa: F811
    ask("rsi_pullback")
    assert service._given("2026-12-23") == {"rsi_pullback": 1.0}  # what results are divided by


@pytest.mark.parametrize("broken", ["[]", '{"sizes": [], "would": 3, "unsure": 5}', "{"])
def test_a_broken_day_file_is_started_again(market, broken):  # noqa: F811
    service.folder.mkdir(parents=True, exist_ok=True)
    (service.folder / "2026-12-23.json").write_text(broken)
    assert service._given("2026-12-23") == {}
    assert ask("rsi_pullback")["size"] == 1.0
    kept = json.loads((service.folder / "2026-12-23.json").read_text())
    assert kept["sizes"] == {"rsi_pullback": 1.0} and kept["would"] == {"rsi_pullback": 0.5}


@pytest.mark.parametrize(("settings", "size"), [(None, 1.0), (STATE, 0.5)])
def test_when_the_shadow_cant_be_worked_out_the_algo_still_gets_its_size(market, settings, size):  # noqa: F811
    """It reads all saved fills, which the answer itself doesn't need while the risk part is off."""
    if settings:
        service.save(settings, "test")
    fills = Path(service.executions)
    fills.mkdir(parents=True)
    (fills / "2026-11-24.json").write_text("{")
    assert ask("rsi_pullback")["size"] == size
    kept = json.loads((service.folder / "2026-12-23.json").read_text())
    assert kept["sizes"] == {"rsi_pullback": size} and kept["would"] == {}


def test_without_vix_nothing_is_guessed_and_it_is_filled_in_when_asked_again(market):  # noqa: F811
    figure, market.bars["VIX"] = market.bars["VIX"], None
    assert ask("rsi_pullback")["size"] == ask("orb")["size"] == 1.0
    kept = json.loads((service.folder / "2026-12-23.json").read_text())
    assert kept["would"] == {"orb": 1.0}  # it doesn't follow the market's state
    market.bars["VIX"] = figure
    assert ask("rsi_pullback") == {"size": 1.0, "why": "as given earlier today"}
    kept = json.loads((service.folder / "2026-12-23.json").read_text())
    assert (
        kept["would"] == {"orb": 1.0, "rsi_pullback": 0.5} and kept["sizes"]["rsi_pullback"] == 1.0
    )
