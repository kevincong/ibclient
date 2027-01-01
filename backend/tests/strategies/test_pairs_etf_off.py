"""PAIR_ETF=0 (on paper since REGISTRY R119): no new ETF pair opens, and one that is still held keeps its exits."""

import pairs_stat_arb_algo as ps
import pytest

from tests.strategies.test_pairs_exits import BOTH, PAIR, cycle, desk, hold  # noqa: F401  (desk: a fixture)


@pytest.mark.parametrize("on", [True, False])
def test_a_wide_spread_opens_a_pair_only_when_they_are_on(broker, desk, monkeypatch, on):  # noqa: F811
    monkeypatch.setattr(ps, "ETF_ENABLED", on)
    hold(broker, desk, {"EWA": 0, "EWC": 0})
    broker.positions.clear()
    desk.open_pairs.clear()
    desk.z = 2.5
    orders = cycle(broker, desk)
    assert (PAIR in desk.open_pairs) is on
    assert {o[0] for o in orders} == (set(PAIR) if on else set())


def test_a_pair_held_when_they_go_off_is_adopted_and_closes_by_its_own_rule(
    broker,
    desk,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(ps, "ETF_ENABLED", False)
    desk.open_pairs.clear()  # a restart
    cycle(broker, desk, desk._reconcile)
    assert PAIR in desk.open_pairs
    desk.z = 1.5
    assert cycle(broker, desk) == [] and PAIR in desk.open_pairs
    desk.z = 0.4
    assert cycle(broker, desk) == BOTH and desk.open_pairs == {}


def test_the_dashboard_starts_it_with_the_etf_pairs_off():
    from app.services.algos.algo_service import ALGOS

    env = next(a["run_env"] for a in ALGOS if a["key"] == "pairs_stat_arb")
    assert (
        env["PAIR_ETF"] == "0" and env["PAIR_SYMBOLS"] == "XLK:VUG,EWA:EWC"
    )  # held ones: still its own
