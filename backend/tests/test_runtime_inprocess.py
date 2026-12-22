"""``utils.runtime`` in-process: the stop / flatten signals, a crash, ``close`` always running, and
the logger. ``test_algo_runtime.py`` covers SIGINT with the signal ignored in a real subprocess; these
run ``run_algo`` inside pytest (so they are measured) and deliver real signals to the test process."""

import asyncio
import os
import signal

import pytest

from utils import run_logger, runtime
from utils.runtime import make_logger, run_algo

REAL_WRITE_LINE = run_logger.write_line  # before conftest's autouse stub replaces it


class FakeAlgo:
    """Runs until cancelled; sends itself ``sig`` shortly after starting when asked."""

    def __init__(self, sig=None, crash=None, finish=False):
        self.sig, self.crash, self.finish = sig, crash, finish
        self.events: list[str] = []

    async def run(self):
        self.events.append("run")
        loop = asyncio.get_running_loop()
        if self.sig:
            loop.call_later(0.05, os.kill, os.getpid(), self.sig)
        if self.crash:
            await asyncio.sleep(0.01)
            raise self.crash
        if self.finish:
            return
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.events.append("run cancelled")
            raise

    async def flatten_owned(self):
        self.events.append("flatten")

    async def close(self):
        self.events.append("close")


@pytest.fixture
def lines():
    out: list[str] = []
    return out


def go(algo, lines):
    run_algo(algo, lines.append)
    return algo.events


def test_sigterm_stops_the_run_closes_and_does_not_flatten(lines):
    events = go(FakeAlgo(sig=signal.SIGTERM), lines)
    assert events == ["run", "run cancelled", "close"]
    assert lines == ["stopping (terminated)"]


def test_sigint_is_handled_like_sigterm(lines):
    events = go(FakeAlgo(sig=signal.SIGINT), lines)
    assert events == ["run", "run cancelled", "close"] and lines == ["stopping (terminated)"]


def test_the_flatten_signal_cancels_the_run_then_closes_only_its_own_positions_then_closes(lines):
    events = go(FakeAlgo(sig=runtime.FLATTEN_SIGNAL), lines)
    assert events == ["run", "run cancelled", "flatten", "close"]  # the order is the contract
    assert lines == [
        "flatten requested: stopping and closing this algo's positions",
        "flatten finished; stopping",
    ]


class Ledger:
    def owned(self, positions):
        return positions


class HeldBackend:
    """Positions reads that show the algo's own shares for ``held_reads`` reads, then flat."""

    def __init__(self, held_reads, fail_first=False):
        self.ledger, self.reads, self.held_reads, self.fail_first = (
            Ledger(),
            0,
            held_reads,
            fail_first,
        )

    async def positions_or_none(self):
        self.reads += 1
        if self.fail_first and self.reads == 1:
            return None
        return {"SOXL": {"position": 12}} if self.reads <= self.held_reads else {}


@pytest.fixture
def fast_retries(monkeypatch):
    monkeypatch.setattr(runtime, "FLATTEN_RETRY_S", 0.01)
    monkeypatch.setattr(runtime, "FLATTEN_DEADLINE_S", 0.2)


def test_a_flatten_whose_close_did_not_fill_closes_again_until_flat(lines, fast_retries):
    """The process used to exit after one try, its stop already cancelled and the position held."""
    algo = FakeAlgo(sig=runtime.FLATTEN_SIGNAL)
    algo.backend = HeldBackend(held_reads=2, fail_first=True)  # unreadable, held, then flat
    events = go(algo, lines)
    assert events == ["run", "run cancelled", "flatten", "flatten", "flatten", "close"]
    assert lines == [
        "flatten requested: stopping and closing this algo's positions",
        "flatten: still holding unknown (positions unreadable); closing again",
        "flatten: still holding SOXL 12; closing again",
        "flatten finished; stopping",
    ]


def test_a_flatten_still_held_at_the_deadline_says_so_and_never_claims_it_finished(
    lines, fast_retries
):
    algo = FakeAlgo(sig=runtime.FLATTEN_SIGNAL)
    algo.backend = HeldBackend(held_reads=10**6)
    events = go(algo, lines)
    assert events.count("flatten") > 1 and events[-1] == "close"
    assert lines[-2].startswith("flatten error: still holding SOXL 12 after 0 s of closes")
    assert lines[-1] == (
        "flatten error: no stop put back on SOXL 12 (this algo has no stop logic to restore); "
        "check the account"
    )
    assert "flatten finished; stopping" not in lines


class RestoringAlgo(FakeAlgo):
    """A flatten that never closes; ``restore_stops`` answers ``answer``."""

    def __init__(self, answer, **kw):
        super().__init__(**kw)
        self.answer, self.restored = answer, []

    async def restore_stops(self, held):
        self.restored.append(dict(held))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_a_close_that_keeps_failing_gets_its_stop_back_before_the_process_exits(
    lines, fast_retries
):
    algo = RestoringAlgo({"SOXL": "stop 7 @ 41.20"}, sig=runtime.FLATTEN_SIGNAL)
    algo.backend = HeldBackend(held_reads=10**6)
    events = go(algo, lines)
    assert algo.restored == [{"SOXL": 12}]  # once, at the deadline, with what is still held
    assert events[-1] == "close"
    assert lines[-1] == "flatten: [SOXL] stop 7 @ 41.20 put back; the position stays protected"


def test_a_stop_that_could_not_be_put_back_is_named(lines, fast_retries):
    algo = RestoringAlgo({"SOXL": None}, sig=runtime.FLATTEN_SIGNAL)
    algo.backend = HeldBackend(held_reads=10**6)
    go(algo, lines)
    assert lines[-1] == "flatten error: [SOXL] no stop could be put back; check the account"


def test_a_restore_that_raises_still_names_what_is_unprotected(lines, fast_retries):
    algo = RestoringAlgo(RuntimeError("backend down"), sig=runtime.FLATTEN_SIGNAL)
    algo.backend = HeldBackend(held_reads=10**6)
    events = go(algo, lines)
    assert "flatten error: putting stops back failed (backend down); check the account" in lines
    assert lines[-1] == "flatten error: [SOXL] no stop could be put back; check the account"
    assert events[-1] == "close"


class UnreadableBackend(HeldBackend):
    async def positions_or_none(self):
        return None


def test_unreadable_positions_at_the_deadline_say_no_stop_was_put_back(lines, fast_retries):
    algo = RestoringAlgo({"SOXL": "stop"}, sig=runtime.FLATTEN_SIGNAL)
    algo.backend = UnreadableBackend(held_reads=0)
    go(algo, lines)
    assert algo.restored == []  # it can't tell what is held: nothing is guessed
    assert lines[-1].startswith("flatten error: positions unreadable, so no stop was put back")


def test_a_run_that_ends_by_itself_still_closes(lines):
    assert go(FakeAlgo(finish=True), lines) == ["run", "close"]
    assert lines == []


def test_a_crash_surfaces_and_the_algo_is_still_closed(lines):
    algo = FakeAlgo(crash=RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        run_algo(algo, lines.append)
    assert algo.events == ["run", "close"]


def test_a_keyboard_interrupt_is_logged_and_swallowed(lines, monkeypatch):
    def interrupted(coro):
        coro.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(runtime.asyncio, "run", interrupted)
    run_algo(FakeAlgo(), lines.append)
    assert lines == ["stopping (keyboard interrupt)"]


def test_handlers_are_removed_with_the_loop_so_a_second_run_works(lines):
    for _ in range(2):
        assert go(FakeAlgo(sig=signal.SIGTERM), lines)[-1] == "close"


def test_make_logger_prints_and_appends_to_the_run_file(monkeypatch, capsys):
    written = []
    monkeypatch.setattr(run_logger, "write_line", lambda name, line: written.append((name, line)))
    log = make_logger("some_algo", "%H")
    log("hello")
    out = capsys.readouterr().out
    assert out.startswith("[") and out.strip().endswith("hello")
    assert written and written[0][0] == "some_algo" and written[0][1].endswith("hello")


def _logger_made_in(module_name: str, prefix: str):
    """A logger created at module level by a module named ``module_name``, as an algo does."""
    scope = {"__name__": module_name, "make_logger": make_logger}
    exec(f"log = make_logger({prefix!r})", scope)
    return scope["log"]


@pytest.fixture
def real_sink(monkeypatch, tmp_path):
    monkeypatch.setattr(run_logger, "write_line", REAL_WRITE_LINE)
    monkeypatch.setattr(run_logger, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(run_logger, "_sinks", {})
    monkeypatch.setattr(run_logger, "_registered", set())
    monkeypatch.setattr(run_logger, "_main", set())
    yield tmp_path
    for sink in run_logger._sinks.values():
        sink.close()


def test_an_imported_algo_module_never_takes_the_running_algos_log_or_marker(real_sink, capsys):
    """12-05: a read-only check imported the Quote Recorder and called a method that logs: its line
    opened a second run log and rewrote the running recorder's pid marker, deleted at its exit, so
    /algos showed the recorder stopped while it kept recording."""
    marker = real_sink / "quote_recorder.pid"
    marker.write_text("89250")  # the running recorder's
    log = _logger_made_in("utils.quote_recorder", "quote_recorder")
    log("9 held symbols: following the 8 newest (QREC_FOLLOW_MAX)")
    assert capsys.readouterr().out.strip().endswith("(QREC_FOLLOW_MAX)")  # still on the console
    assert sorted(p.name for p in real_sink.iterdir()) == ["quote_recorder.pid"]
    assert marker.read_text() == "89250"


def test_the_algos_own_run_opens_its_log_and_marker(real_sink):
    log = _logger_made_in("__main__", "quote_recorder")
    log("following top_trade_rate's holdings")
    logs = [p for p in real_sink.iterdir() if p.suffix == ".log"]
    assert len(logs) == 1 and logs[0].read_text().strip().endswith("holdings")
    assert (real_sink / "quote_recorder.pid").read_text() == str(os.getpid())


class OrderBackend:
    """The real client over a backend that takes ``wait`` s to answer an entry (its fill wait)."""

    def __init__(self, lines, wait):
        import httpx

        from utils import BackendClient

        self.sent: list[tuple[str, dict]] = []

        async def handler(request):
            import json

            body = json.loads(request.content) if request.content else {}
            self.sent.append((request.url.path, body))
            data = {"orderId": 7, "status": "Filled", "filled": 0, "avgFillPrice": 10.0}
            if request.url.path == "/orders/limit":
                await asyncio.sleep(wait)
                data |= {"status": "Submitted", "filled": 4}
            elif request.url.path == "/orders/7":
                data |= {"status": "Cancelled", "filled": 6}
            return httpx.Response(200, json={"success": True, "data": data})

        self.client = BackendClient(lines.append, base_url="http://test", owner="stop-test")
        self.client.http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://test"
        )


class Entering(FakeAlgo):
    """Stopped (``sig``, sent ``times`` times) while its entry waits for the fill."""

    def __init__(self, sig, lines, wait=0.3, times=1):
        super().__init__()
        self.sig, self.times, self.desk = sig, times, OrderBackend(lines, wait)
        self.backend = self.desk.client

    async def run(self):
        loop = asyncio.get_running_loop()
        for i in range(self.times):
            loop.call_later(0.05 + 0.05 * i, os.kill, os.getpid(), self.sig)
        await self.backend.fill_limit("AAPL", "BUY", 10, 10.0)
        self.events.append("entry booked")
        await asyncio.sleep(30)

    async def flatten_owned(self):
        self.events.append(f"flatten {self.backend.ledger.shares('AAPL'):g}")


def test_a_stop_during_an_entry_waits_until_its_fill_is_booked(lines):
    """Cut in the fill wait, the backend still filled 6 shares no ledger held, and the rest of the
    order kept working: after a restart nobody owned them."""
    algo = Entering(signal.SIGINT, lines)
    go(algo, lines)
    assert algo.backend.ledger.shares("AAPL") == 6
    assert ("/orders/cancel/7", {}) in algo.desk.sent
    assert lines == ["stopping once the order in progress is done", "stopping (terminated)"]


def test_a_flatten_during_an_entry_closes_what_it_bought(lines, monkeypatch):
    async def flat(algo):
        return {}

    monkeypatch.setattr(runtime, "still_held", flat)
    assert "flatten 6" in go(Entering(runtime.FLATTEN_SIGNAL, lines), lines)


def test_a_second_stop_signal_does_not_wait(lines):
    algo = Entering(signal.SIGINT, lines, wait=5, times=2)
    go(algo, lines)
    assert algo.events == ["close"] and algo.backend.ledger.shares("AAPL") == 0


def test_a_stop_gives_up_on_an_order_that_never_ends(lines, monkeypatch):
    monkeypatch.setattr(runtime, "ORDER_WORK_WAIT_S", 0.1)
    go(Entering(signal.SIGTERM, lines, wait=5), lines)
    assert any("still in progress" in x and "check the account" in x for x in lines)


def test_a_stop_between_two_stops_leaves_the_new_one_working(lines, broker):
    """ORB's break-even ratchet: the old stop cancelled, the new one not placed yet."""
    import opening_range_breakout_algo as orb

    algo = orb.OpeningRangeBreakoutAlgo()
    placed = []

    async def cancelled(order_id, symbol="", held=0.0):
        os.kill(os.getpid(), signal.SIGINT)
        await asyncio.sleep(0.05)
        return "done"

    async def place_stop(symbol, shares, price, *a, **k):
        placed.append((symbol, shares))
        return 8

    algo.backend.cancel_confirmed, algo.backend.place_stop = cancelled, place_stop
    pos = orb.ActivePosition("AAPL", 10, 100.0, 99.0, orb.now_ny(), hard_stop_id=7)

    async def run():
        algo.backend.http = broker.client()
        await algo._ratchet_to_breakeven(pos, 1.0)
        await asyncio.sleep(30)

    algo.run = run
    run_algo(algo, lines.append)
    assert placed == [("AAPL", 10)] and pos.hard_stop_id == 8
