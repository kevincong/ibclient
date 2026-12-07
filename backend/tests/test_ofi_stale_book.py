"""Order flow doesn't trade on a frozen book: a read IB hasn't changed for MAX_BOOK_AGE_S is no read
(no entry, no imbalance sample; an open scalp's checks fall back to the quote)."""

import asyncio

import order_flow_imbalance_algo as ofi

BOOK = {
    "bids": [{"price": 100.0, "size": 900}, {"price": 99.99, "size": 500}],
    "asks": [{"price": 100.01, "size": 100}],
}


class Backend:
    def __init__(self, age):
        self.age = age

    async def depth(self, symbol, num_rows=5):
        return dict(BOOK, age_s=self.age)


def read(age):
    algo = ofi.OrderFlowImbalanceAlgo()
    algo.backend = Backend(age)
    return asyncio.run(algo._read_book("SOXX"))


def test_a_frozen_book_is_no_read():
    assert read(ofi.MAX_BOOK_AGE_S + 0.1) is None


def test_a_fresh_book_and_a_backend_without_the_age_are_read():
    assert read(0.2).imbalance > 0.5
    assert read(None).imbalance > 0.5  # the simulator reports no age: never gated
