"""A book's age = seconds since IB last changed one of its rows: a quote update on the shared
ticker doesn't count, a cancel stops the watch."""

from types import SimpleNamespace

from ib_async.ticker import TickerUpdateEvent

from app.core.ib import market_data as md


def _ticker():
    return SimpleNamespace(updateEvent=TickerUpdateEvent("updateEvent"), domTicks=[])


def test_book_age_counts_depth_ticks_only_and_stops_on_cancel(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(md.time, "monotonic", lambda: now[0])
    ticker = _ticker()
    ib = SimpleNamespace(reqMktDepth=lambda *a, **k: ticker, cancelMktDepth=lambda *a, **k: None)
    pool = md._DepthPool()
    c = SimpleNamespace(conId=7)
    pool._subscribe(ib, c, ("", 5, True))
    assert pool.book_age(c) is None  # nothing from IB yet

    ticker.domTicks = ["row"]
    ticker.updateEvent.emit(ticker)
    now[0] = 103.0
    assert pool.book_age(c) == 3.0

    ticker.domTicks = []  # a quote tick on the shared ticker: the book didn't change
    ticker.updateEvent.emit(ticker)
    now[0] = 108.0
    assert pool.book_age(c) == 8.0

    pool._cancel(ib, c, ("", 5, True))
    ticker.domTicks = ["row"]
    ticker.updateEvent.emit(ticker)  # after the cancel nothing is noted
    assert pool.book_age(c) is None
    assert len(ticker.updateEvent) == 0  # the handler is detached
