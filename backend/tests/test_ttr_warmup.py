"""Top trade rate: the turn warm-up A/B (TTR_WARMUP_SECONDS / TTR_WARMUP_AB)."""

import pytest

from tests.test_algos import _ttr_algo


@pytest.fixture
def algo(broker, monkeypatch):
    tt, a = _ttr_algo(broker, monkeypatch)
    rows = []
    monkeypatch.setattr(tt.run_logger, "append_csv", lambda name, row: rows.append((name, row)))
    return tt, a, rows


def _clock(tt, monkeypatch, t):
    monkeypatch.setattr(tt.clock, "monotonic", lambda: t["now"])


def test_off_by_default_no_arms_but_the_turn_is_logged(algo):
    _tt, a, rows = algo
    a._start_turn_arm("AAA")
    assert a._turn_arm == {} and not a._in_warmup("AAA")
    assert [(n, r["symbol"], r["arm"], r["event"]) for n, r in rows] == [
        ("top_trade_rate_turns", "AAA", "-", "turn")
    ]


def test_arms_split_both_ways_and_are_logged(algo, monkeypatch):
    tt, a, rows = algo
    monkeypatch.setattr(tt, "WARMUP_SECONDS", 60)
    monkeypatch.setattr(tt, "WARMUP_AB", True)
    for i in range(40):
        a._start_turn_arm(f"S{i}")
    arms = list(a._turn_arm.values())
    assert 8 < arms.count("W") < 32 and arms.count("A") > 8
    assert len(rows) == 40
    assert {n for n, _ in rows} == {"top_trade_rate_turns"}
    assert {r["event"] for _, r in rows} == {"turn"}


def test_warmup_only_blocks_arm_w_during_the_first_seconds(algo, monkeypatch):
    tt, a, _ = algo
    t = {"now": 100.0}
    _clock(tt, monkeypatch, t)
    monkeypatch.setattr(tt, "WARMUP_SECONDS", 60)
    a._turn_started |= {"W1": 100.0, "A1": 100.0}
    a._turn_arm |= {"W1": "W", "A1": "A"}
    t["now"] = 130.0
    assert a._in_warmup("W1") and not a._in_warmup("A1")
    t["now"] = 161.0
    assert not a._in_warmup("W1")


def test_without_ab_every_turn_warms_up(algo, monkeypatch):
    tt, a, _ = algo
    monkeypatch.setattr(tt, "WARMUP_SECONDS", 60)
    monkeypatch.setattr(tt, "WARMUP_AB", False)
    for s in ("X", "Y", "Z"):
        a._start_turn_arm(s)
    assert set(a._turn_arm.values()) == {"W"}


def test_banner_label_says_whether_the_ab_is_on(algo, monkeypatch):
    tt, _a, _ = algo
    assert tt.warmup_label() == "off"
    monkeypatch.setattr(tt, "WARMUP_SECONDS", 60)
    monkeypatch.setattr(tt, "WARMUP_AB", True)
    assert tt.warmup_label() == "60s A/B"
    monkeypatch.setattr(tt, "WARMUP_AB", False)
    assert tt.warmup_label() == "60s every turn"


def test_signals_are_logged_with_the_warmup_off(algo, monkeypatch):
    """Signals per watch are read from the turns file: a signal row must be there whether or
    not the warm-up A/B runs (it was written only with TTR_WARMUP_SECONDS > 0)."""
    import asyncio

    tt, a, rows = algo
    assert tt.WARMUP_SECONDS == 0

    async def blocked():
        return "test: stop after the signal"

    monkeypatch.setattr(a, "_entry_blocker", blocked)
    watch = tt.Watch("AAA", price=10.0, shares=10, stop_pct=0.01, vol30=0.01)
    watch.samples.extend([0.7] * tt.IMBALANCE_WINDOW)
    asyncio.run(a._enter_on_signal(watch, 1))
    assert [(r["symbol"], r["arm"], r["event"], r["imbalance_mean"]) for _, r in rows] == [
        ("AAA", "-", "signal", 0.7)
    ]


def test_a_short_signal_on_a_rule_201_name_is_skipped(algo, broker, monkeypatch):
    """TTR_SKIP_SSR_SHORTS (default on): a short signal on a restricted name, or one whose state
    is unknown, enters nothing; an unrestricted short and a long on a restricted name go on to
    the entry as before. Off: /market/ssr is never asked."""
    import asyncio

    tt, a, _ = algo
    assert tt.SKIP_SSR_SHORTS
    entered = []

    async def open_position(symbol, *args, side=1, **kwargs):
        entered.append((symbol, side))
        return False

    async def no_blocker():
        return None

    monkeypatch.setattr(a, "_open_position", open_position)
    monkeypatch.setattr(a, "_entry_blocker", no_blocker)
    broker.ssr = {"RST": True, "OK": False}  # UNK: the route answers 404 -> None

    def signal(symbol, side):
        watch = tt.Watch(symbol, price=10.0, shares=10, stop_pct=0.01, vol30=0.01)
        watch.samples.extend([0.7 * side] * tt.IMBALANCE_WINDOW)
        asyncio.run(a._enter_on_signal(watch, side))

    for symbol, side in (("RST", -1), ("UNK", -1), ("OK", -1), ("RST", 1)):
        signal(symbol, side)
    assert entered == [("OK", -1), ("RST", 1)]
    entered.clear()
    broker.requests.clear()
    monkeypatch.setattr(tt, "SKIP_SSR_SHORTS", False)
    signal("RST", -1)
    assert entered == [("RST", -1)]
    assert not any("/market/ssr/" in r.url.path for r in broker.requests)
