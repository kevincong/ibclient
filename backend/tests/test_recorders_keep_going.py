"""The recorders and the notifier over a failure: what they miss can't be recorded later, so a bad poll, a
backend that doesn't answer or a Discord that refuses must never end one. And the whole tick pipeline once."""

import asyncio
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from utils import book_recorder, discord_notifier, memory_recorder, quote_recorder, tick_recorder

LOOPS = {
    memory_recorder: (memory_recorder.MemoryRecorder, ["poll", "report_and_prune"]),
    quote_recorder: (quote_recorder.QuoteRecorder, ["poll", "poll_held"]),
    tick_recorder: (tick_recorder.TickRecorder, ["poll"]),
    book_recorder: (book_recorder.BookRecorder, ["refresh_watch", "poll_depth", "poll_followed"]),
    discord_notifier: (discord_notifier.DiscordNotifier, ["tick"]),
}


@pytest.fixture
def quick(monkeypatch):
    """No waiting between polls."""
    real = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s, result=None: real(0, result))


@pytest.mark.parametrize("module", LOOPS, ids=lambda m: m.__name__.split(".")[-1])
def test_a_failed_poll_is_logged_and_the_next_one_comes(monkeypatch, quick, module):
    make, steps = LOOPS[module]
    said: list[str] = []
    monkeypatch.setattr(module, "log", said.append)
    if module is quote_recorder:
        monkeypatch.setattr(module, "FOLLOW", ["top_trade_rate"])
    recorder = make()
    calls = dict.fromkeys(steps, 0)

    def failing(name):
        async def step():
            calls[name] += 1
            if calls[name] == 1:
                raise RuntimeError(f"{name} broke")

        return step

    for name in steps:
        monkeypatch.setattr(recorder, name, failing(name))

    async def run():
        running = asyncio.ensure_future(recorder.run())
        for _ in range(200):
            await asyncio.sleep(0)
            assert not running.done(), "it stopped"
            if min(calls.values()) >= 3:
                break
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        await recorder.close()

    asyncio.run(run())
    assert min(calls.values()) >= 3
    for name in steps:
        assert sum(f"{name} broke" in line for line in said) == 1


# ---- Discord


def notifier(answers):
    """A notifier whose Discord gives these answers, one a post: a status, (status, body) or an error."""
    said: list[str] = []
    n = discord_notifier.DiscordNotifier(say=said.append)
    n.hooks = {"alerts": "https://discord.invalid/hook"}
    posts = []

    def answer(request):
        posts.append(request)
        got = answers.pop(0)
        if isinstance(got, Exception):
            raise got
        status, body = got if isinstance(got, tuple) else (got, "")
        return httpx.Response(status, text=body)

    n._http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return n, posts, said


@pytest.mark.parametrize(
    ("answers", "posted", "tries"),
    [
        ([204], True, 1),
        ([(429, '{"retry_after": 0.3}'), 204], True, 2),
        ([(429, "<html>rate limited</html>"), 204], True, 2),  # its front door answers with a page
        ([httpx.ConnectError("down"), 204], True, 2),
        ([httpx.ReadTimeout("slow")] * 4, False, 4),
        ([404], False, 1),  # a deleted webhook: asking again won't help
    ],
)
def test_a_message_is_tried_again_when_that_can_help(quick, answers, posted, tries):
    n, posts, _ = notifier(list(answers))

    async def run():
        ok = await n._post("alerts", "text @everyone")
        await n.close()
        return ok

    assert asyncio.run(run()) is posted and len(posts) == tries
    assert b'"parse":[]' in posts[0].content.replace(
        b" ", b""
    )  # a text can't ping the whole server


def test_a_channel_without_a_webhook_is_left_alone(quick):
    n, posts, _ = notifier([])

    async def run():
        ok = await n._post("fills", "text")
        await n.close()
        return ok

    assert asyncio.run(run()) is False and posts == []


def test_webhooks_come_from_the_environment_before_the_file(monkeypatch, tmp_path):
    for channel in discord_notifier.CHANNELS:
        monkeypatch.delenv(f"DISCORD_WEBHOOK_{channel.upper()}", raising=False)
    env = tmp_path / ".env"
    env.write_text("DISCORD_WEBHOOK_ALERTS=file\nDISCORD_WEBHOOK_FILLS=file\n")
    monkeypatch.setenv("DISCORD_WEBHOOK_ALERTS", "environment")
    assert discord_notifier.webhooks(str(env)) == {"alerts": "environment", "fills": "file"}
    assert discord_notifier.webhooks(str(tmp_path / "none")) == {"alerts": "environment"}


# ---- what the memory recorder reads


def test_memory_reads_answer_even_where_a_command_is_missing(monkeypatch):
    assert memory_recorder._run(["/no/such/command"]) == ""
    row = memory_recorder.system_memory()
    assert {"free_pct", "swap_used_mb", "swap_total_mb"} <= set(row)


def test_a_memory_report_without_a_webhook_stays_in_the_log(monkeypatch):
    monkeypatch.setattr(discord_notifier, "webhooks", lambda *a: {})
    assert asyncio.run(memory_recorder.discord_post("alerts", ["x"])) is None


# ---- ticks


def test_a_whole_tick_day_from_the_stream_to_parquet_and_back():
    """The tick pipeline's own check, a hundredth of a day: recorded, closed, converted, read back the same."""
    script = Path(__file__).resolve().parents[2] / "scripts" / "simulate_tick_day.py"
    done = subprocess.run(
        [sys.executable, str(script), "--scale", "0.01"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    assert "all checks passed" in done.stdout and "FAIL" not in done.stdout


def test_ticks_lost_between_polls_are_counted_and_a_silent_backend_costs_nothing(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(tick_recorder, "SYMBOLS", ["SPY", "QQQ"])
    said: list[str] = []
    monkeypatch.setattr(tick_recorder, "log", said.append)
    recorder = tick_recorder.TickRecorder()
    recorder.dir = str(tmp_path)
    answers = {"SPY": {"seq": 7, "dropped": 3, "ticks": []}, "QQQ": None}

    async def ticks(symbol, since=0):
        return answers[symbol]

    monkeypatch.setattr(recorder.backend, "ticks", ticks)

    async def run():
        await recorder.poll()
        await recorder.close()

    asyncio.run(run())
    assert recorder.dropped == 3 and recorder.seq == {"SPY": 7, "QQQ": 0}
    assert any("3 ticks lost" in line for line in said) and list(tmp_path.iterdir()) == []


def test_a_tick_is_saved_to_the_millisecond_with_every_field(monkeypatch, tmp_path):
    monkeypatch.setattr(tick_recorder, "SYMBOLS", ["SPY"])
    recorder = tick_recorder.TickRecorder()
    recorder.dir = str(tmp_path)
    at = 1798131600.123  # 2026-12-24 12:00 New York
    quote, trade = (
        [1, "q", at, 690.01, 690.02, 300, 400],
        [2, "t", at + 0.004, 690.02, 7, "ARCA", "TI", False, True],
    )

    async def ticks(symbol, since=0):
        return {"seq": 2, "dropped": 0, "ticks": [quote, trade]}

    monkeypatch.setattr(recorder.backend, "ticks", ticks)

    async def run():
        await recorder.poll()
        await recorder.close()

    asyncio.run(run())
    kept = {p.name: p.read_text().split() for p in (tmp_path / "2026-12-24").iterdir()}
    assert kept["SPY_quotes.csv"][1] == "1798131600.123,690.01,690.02,300,400"
    assert kept["SPY_trades.csv"][1] == "1798131600.127,690.02,7,ARCA,TI,False,True"
