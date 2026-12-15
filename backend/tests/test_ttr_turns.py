"""Top trade rate: the turns file (logs/top_trade_rate_turns.csv) and the signal gates."""

import pytest

from tests.test_algos import _ttr_algo


@pytest.fixture
def algo(broker, monkeypatch):
    tt, a = _ttr_algo(broker, monkeypatch)
    rows = []
    monkeypatch.setattr(tt.run_logger, "append_csv", lambda name, row: rows.append((name, row)))
    return tt, a, rows


def test_a_new_turn_is_logged_without_an_arm(algo):
    _tt, a, rows = algo
    a._start_turn("AAA")
    assert a._open_turns == {"AAA"}
    assert [(n, r["symbol"], r["arm"], r["event"]) for n, r in rows] == [
        ("top_trade_rate_turns", "AAA", "-", "turn")
    ]


def test_the_warmup_ab_is_gone(algo):
    """R29's warm-up A/B was invalid (turns lasted ~62 s, not the 180 s it assumed) and is removed:
    its settings no longer exist, so a stale TTR_WARMUP_* in an env changes nothing."""
    tt, a, _ = algo
    assert not hasattr(tt, "WARMUP_SECONDS") and not hasattr(tt, "WARMUP_AB")
    assert not hasattr(a, "_in_warmup") and not hasattr(a, "_turn_arm")


def test_signals_are_logged(algo, monkeypatch):
    """Signals per watch are read from the turns file: every signal writes a row."""
    import asyncio

    tt, a, rows = algo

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
