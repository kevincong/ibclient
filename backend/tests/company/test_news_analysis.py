"""The backend's news models (FinBERT, Claude's second look) and what the news algo makes of their answers."""

import asyncio

import news_sentiment_algo as algo
import pytest
from backtest.sim import server

from app.api import news as api
from app.core.company import finbert
from app.core.errors import ModelUnavailableError
from app.core.orders.order_tags import ORDER_REF
from app.models.news import SecondLookRequest, ToneRequest
from app.services.company import news_analysis_service as service_module
from app.services.company.news_analysis_service import NewsAnalysisService


def test_net_goes_by_the_models_label_names():
    labels = {0: "positive", 1: "negative", 2: "neutral"}
    assert finbert.net([0.7, 0.1, 0.2], labels) == 0.6
    assert finbert.net([0.1, 0.7, 0.2], {0: "negative", 1: "neutral", 2: "Positive"}) == 0.1


class Model:
    def score(self, headlines):
        return [0.9] * len(headlines)


def test_finbert_is_loaded_once_and_a_failed_load_is_a_503_without_retrying_at_once(monkeypatch):
    loads = []

    def load():
        loads.append(1)
        return Model()

    monkeypatch.setattr(finbert, "FinBert", load)
    service = NewsAnalysisService()

    async def twice():
        return await service.tones(["a"]), await service.tones(["b", "c"])

    assert asyncio.run(twice()) == ([0.9], [0.9, 0.9]) and len(loads) == 1

    def missing():
        loads.append(1)
        raise ImportError("torch")

    monkeypatch.setattr(finbert, "FinBert", missing)
    service = NewsAnalysisService()
    for _ in range(2):
        with pytest.raises(ModelUnavailableError):
            asyncio.run(service.tones(["a"]))
    assert len(loads) == 2


class Reply:
    def __init__(self, text='{"verdict": "buy", "reason": "raised"}', stop="end_turn", fails=False):
        self.text, self.stop, self.fails, self.asked = text, stop, fails, []

    async def create(self, run_id, **request):
        self.asked.append(request)
        if self.fails:
            raise RuntimeError("daily cap")
        return {"stop_reason": self.stop, "content": [{"type": "text", "text": self.text}]}


def ask(service):
    return asyncio.run(
        service.second_look(
            "algo:x",
            "AAPL",
            "apple",
            "Apple raises guidance",
            -0.01,
            "sells it at the close",
            price=101.0,
            price_then=100.0,
            prev_close=99.0,
        )
    )


@pytest.mark.parametrize(
    "reply, buy",
    [
        (Reply(), True),
        (Reply('{"verdict": "skip", "reason": "old"}'), False),
        (Reply("no"), False),
        (Reply(stop="refusal"), False),
        (Reply(fails=True), False),
    ],
)
def test_claude_is_asked_and_anything_but_a_clear_buy_is_a_skip(monkeypatch, tmp_path, reply, buy):
    monkeypatch.setattr(service_module, "DIR", tmp_path)
    service = NewsAnalysisService()
    service.claude, service._paper = reply, lambda: True
    assert ask(service)[0] is buy
    request = reply.asked[0]
    question = request["messages"][0]["content"]
    assert "+1.00%" in question and "+2.02%" in question
    assert "sells it at the close" in request["system"]


@pytest.mark.parametrize(
    "accounts, paper", [(["DU1"], True), (["U1"], False), (["DU1", "U1"], False), (None, False)]
)
def test_claude_is_asked_on_a_paper_account_only(monkeypatch, tmp_path, accounts, paper):
    monkeypatch.setattr(service_module, "DIR", tmp_path)

    class Ib:
        def managedAccounts(self):
            return accounts

    def get_ib():
        if accounts is None:
            raise RuntimeError("not connected")
        return Ib()

    monkeypatch.setattr(service_module.ib_connection, "get_ib", get_ib)
    service = NewsAnalysisService()
    service.claude = Reply()
    assert ask(service)[0] is paper and bool(service.claude.asked) is paper


def holder(monkeypatch, require=True, second_look=True):
    monkeypatch.setattr(algo, "REQUIRE_FINBERT", require)
    monkeypatch.setattr(algo, "SECOND_LOOK", second_look)
    lines: list[str] = []
    monkeypatch.setattr(algo, "log", lines.append)
    one = algo.QuickNewsAlgo.__new__(algo.QuickNewsAlgo)
    one.doubted, one.agreed, one.read_at = {}, set(), {}
    return one, lines


@pytest.mark.parametrize(
    "require, second_look, tone, stands, asked",
    [
        (True, True, 0.9, 4, False),  # both agree
        (True, True, 0.1, 4, True),  # doubted: Claude's to say
        (True, False, 0.1, 0, False),  # doubted and no Claude
        (True, True, None, 0, False),  # no FinBERT: nothing is bought
        (False, True, 0.1, 4, False),  # FinBERT not asked for
    ],
)
def test_what_a_bullish_score_is_worth(monkeypatch, require, second_look, tone, stands, asked):
    one, _ = holder(monkeypatch, require, second_look)
    assert one._agreed("AAPL", "Apple raises guidance", 4, tone) == stands
    assert bool(one.doubted) is asked
    assert one._agreed("AAPL", "Apple cuts guidance", -4, tone) == -4  # bad news stays the words'


def test_the_algo_asks_the_backend_and_records_the_score(monkeypatch):
    one, lines = holder(monkeypatch)

    class Backend:
        async def news_tones(self, headlines):
            return [0.93]

    one.backend = Backend()
    assert asyncio.run(one._tone("AAPL", "Apple raises guidance")) == 0.93
    assert lines[0].startswith("[AAPL] finbert +0.93 (words +4)")


def test_a_long_round_of_headlines_still_watches_the_positions(monkeypatch):
    monkeypatch.setattr(algo, "SYMBOLS", [f"S{i}" for i in range(60)])
    monkeypatch.setattr(algo, "market_session", lambda _now: "RTH")
    looks, at = [], [100.0]
    monkeypatch.setattr(algo.clock, "monotonic", lambda: at[0])

    class Backend:
        async def positions_or_none(self):
            return {}

    async def monitor():
        looks.append(len(polled))
        one._monitored = at[0]

    async def poll(symbol):
        polled.append(symbol)
        at[0] += 1  # a second a stock
        return 0

    polled: list[str] = []
    one = algo.NewsSentimentAlgo.__new__(algo.NewsSentimentAlgo)
    one.backend, one.active, one._last_news_poll = Backend(), {}, None
    one._monitored = float("-inf")
    one._monitor, one._poll_symbol_news = monitor, poll
    asyncio.run(one._cycle())
    assert looks == [0, algo.CYCLE_SECONDS, 2 * algo.CYCLE_SECONDS]  # by time


def test_the_routes_pass_the_question_and_the_askers_tag_to_the_service(monkeypatch):
    asked = []

    async def tones(headlines):
        return [0.5] * len(headlines)

    async def second_look(owner, **question):
        asked.append((owner, question["symbol"], question["holding"]))
        return True, "yes"

    monkeypatch.setattr(api.news_analysis_service, "tones", tones)
    monkeypatch.setattr(api.news_analysis_service, "second_look", second_look)
    request = SecondLookRequest(
        symbol="aapl",
        company="apple",
        headline="Apple raises guidance",
        tone=0.1,
        holding="sells it",
    )
    token = ORDER_REF.set("algo:news_sentiment")
    try:
        assert asyncio.run(api.tone(ToneRequest(headlines=["a", "b"])))["data"] == {
            "tones": [0.5, 0.5]
        }
        assert asyncio.run(api.second_look(request))["data"] == {"buy": True, "why": "yes"}
    finally:
        ORDER_REF.reset(token)
    assert asked == [("algo:news_sentiment", "AAPL", "sells it")]


def test_a_backtest_serves_the_tone_and_skips_every_second_look(monkeypatch):
    backend = server.SimBackend.__new__(server.SimBackend)
    backend.finbert, backend.requests = None, 0
    monkeypatch.setattr(finbert, "FinBert", Model)

    def post(path, body):
        return asyncio.run(backend.handle("POST", path, {}, body, {}))["data"]

    assert post("/news/tone", {"headlines": ["a"]}) == {"tones": [0.9]}
    assert post("/news/second-look", {})["buy"] is False
