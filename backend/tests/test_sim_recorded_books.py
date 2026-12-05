"""Recorded books served to a simulated algo (`--books-dir`): what it may see, and when the
simulator falls back to its own synthetic book."""

from backtest.book import BookWriter, RecordedBooks
from backtest.synth import MarketSim, SimParams
from test_backtest import DAY, OPEN, flat, make_store

BIDS = [(100.0, 900.0), (99.99, 300.0)]
ASKS = [(100.02, 100.0), (100.03, 200.0)]


def _record(tmp_path):
    root = str(tmp_path / "book_ttr")
    w = BookWriter(root)
    w.write(DAY, "XYZ", OPEN + 60, 100.0, 100.02, 0.62, BIDS, ASKS)
    w.write(DAY, "XYZ", OPEN + 62, 100.0, 100.02)  # quote-only row: no levels
    w.write(DAY, "XYZ", OPEN + 70, 100.01, 100.03, -0.4, [(100.01, 50.0)], [(100.03, 800.0)])
    for f, _ in w._files.values():
        f.close()
    return root


def test_serves_the_latest_recorded_book_never_a_later_one(tmp_path):
    books = RecordedBooks(_record(tmp_path), max_age=2.0)
    assert books.at("XYZ", OPEN + 59.9) is None  # recorded a moment later: not seen yet
    assert books.at("XYZ", OPEN + 61.5).bids == BIDS  # 1.5 s old
    # the quote-only row at +62 has no levels: the +60 book is 2.5 s old by +62.5 -> a miss
    assert books.at("XYZ", OPEN + 62.5) is None
    assert books.at("XYZ", OPEN + 69.9) is None  # the +70 book is in the future
    assert books.at("XYZ", OPEN + 70.0).asks == [(100.03, 800.0)]
    assert books.at("ABC", OPEN + 70.0) is None  # no recording for that symbol
    assert (books.served, books.synthetic) == (2, 4)


def test_market_serves_the_recorded_book_where_fresh_else_its_own(tmp_path):
    store = make_store(tmp_path, {"XYZ": flat(5, 100.0)})
    recorded = MarketSim(store, SimParams(), RecordedBooks(_record(tmp_path)))
    synthetic = MarketSim(store, SimParams())
    at = OPEN + 61
    assert recorded.book("XYZ", at, rows=5) == (BIDS, ASKS)
    assert recorded.book("XYZ", at, rows=1) == (BIDS[:1], ASKS[:1])
    # no fresh recording at +200: the same synthetic book as without --books-dir
    assert recorded.book("XYZ", OPEN + 200) == synthetic.book("XYZ", OPEN + 200)
    assert recorded.book("XYZ", at) != synthetic.book("XYZ", at)
    # quotes (and so fills) stay the simulator's own, recording or not
    assert recorded.quote("XYZ", at) == synthetic.quote("XYZ", at)
    # outside the bars: no book at all, recorded or not
    assert recorded.book("XYZ", OPEN + 3600) is None
