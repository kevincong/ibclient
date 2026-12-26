"""Every algo's main loop as its process runs it: it starts on an account that holds nothing of its own, says
what it runs with, and a failed cycle is logged and doesn't end it. The daily algos hold for days without a
broker stop, so a loop that died would leave their positions to nobody."""

import asyncio
import importlib

import pytest

ONE_LOOP = [
    "soxl_soxs_momentum_algo.SoxlSoxsMomentumAlgo",
    "opening_range_breakout_algo.OpeningRangeBreakoutAlgo",
    "vwap_reversion_algo.VwapReversionAlgo",
    "gap_continuation_algo.GapContinuationAlgo",
    "news_sentiment_algo.NewsSentimentAlgo",
    "etf_dual_momentum_algo.EtfDualMomentumAlgo",
    "pairs_stat_arb_algo.PairsStatArbAlgo",
    "rsi_pullback_algo.RsiPullbackAlgo",
    "month_end_treasury_algo.MonthEndTreasuryAlgo",
    "low_close_rebound_algo.LowCloseReboundAlgo",
    "order_flow_imbalance_algo.OrderFlowImbalanceAlgo",
    "option_regime_algo.OptionRegimeAlgo",
]


@pytest.fixture
def no_pauses(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: real(0))


def started(broker, monkeypatch, name):
    module, cls = name.split(".")
    module = importlib.import_module(module)
    said: list[str] = []
    monkeypatch.setattr(module, "log", said.append)
    algo = getattr(module, cls)()
    algo.backend.http = broker.client()
    return algo, said


@pytest.mark.parametrize("name", ONE_LOOP)
def test_a_failed_cycle_is_logged_and_the_next_one_runs(broker, monkeypatch, no_pauses, name):
    algo, said = started(broker, monkeypatch, name)
    cycles = []

    async def cycle():
        cycles.append(1)
        if len(cycles) == 1:
            raise RuntimeError("a surprise")
        algo._running = False

    algo._cycle = cycle

    async def run():
        await asyncio.wait_for(algo.run(), 5)
        await algo.close()

    asyncio.run(run())
    assert len(cycles) == 2
    assert "algo running via http" in said[-2]
    assert said[-1] == "cycle error: a surprise"
    assert broker.orders == []


def test_each_of_top_trade_rates_loops_survives_a_failure(broker, monkeypatch, no_pauses):
    """Scan, book, quotes and positions run side by side: one that fails goes on, and so do the others."""
    algo, said = started(broker, monkeypatch, "top_trade_rate_algo.TopTradeRateAlgo")
    import top_trade_rate_algo as ttr

    monkeypatch.setattr(ttr, "market_session", lambda now: "RTH")
    monkeypatch.setattr(ttr, "RANK_DEPTH", True)
    calls = dict.fromkeys(("scan", "book", "quotes", "positions"), 0)

    def failing(what, answer=None):
        async def step(*_):
            calls[what] += 1
            if min(calls.values()) >= 2:
                algo._running = False
            if calls[what] == 1:
                raise RuntimeError(f"{what} failed")
            return answer

        return step

    algo.scan_symbols = ["AAPL"]
    algo.fetch_top_trade_rate = failing("scan", ["AAPL"])
    algo.poll_depth = failing("book")
    algo._sample_quotes = failing("quotes")
    algo.monitor_positions = failing("positions")

    async def nothing(*_):
        return None

    algo.refresh_watch = algo.poll_guarded = nothing

    async def run():
        await asyncio.wait_for(algo.run(), 5)
        await algo.close()

    asyncio.run(run())
    assert min(calls.values()) >= 2
    assert {line for line in said if "error" in line} == {
        "scan loop error: scan failed",
        "depth loop error: book failed",
        "quote loop error: quotes failed",
        "monitor loop error: positions failed",
    }
