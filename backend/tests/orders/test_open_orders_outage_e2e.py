"""TWS stops answering its open-order list while everything else looks healthy (12-30, 3.5 h), end
to end: the real backend over a fake IB on a real socket, read by preflight and the Discord alerts."""

import asyncio
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import preflight

import main
from app.core import clock
from app.core.market_calendar import now_ny
from app.services.orders import order_service as order_mod
from tests.scripts.test_algo_smoke_script import MORNING, FakeIB, smoke  # noqa: F401  (the fake's patches)
from tools import discord_notifier


class HangingIB(FakeIB):
    """Holding 10 XYZ; while ``silent`` the open-order list is never answered."""

    def __init__(self):
        super().__init__()
        self.held, self.silent, self.global_cancels = 10, False, 0

    async def reqAllOpenOrdersAsync(self):
        if self.silent:
            await asyncio.get_running_loop().create_future()
        return await super().reqAllOpenOrdersAsync()

    def reqGlobalCancel(self):
        self.global_cancels += 1


@pytest.fixture
def backend(monkeypatch, request):
    """(the fake IB, the backend's address, ``skip``: seconds added to the list's clock)."""
    ib = HangingIB()
    monkeypatch.setattr("tests.scripts.test_algo_smoke_script.FakeIB", lambda: ib)
    request.getfixturevalue("smoke")  # the contracts, quote, session and account around that IB
    clock.use(lambda: MORNING)
    skip = [0.0]
    shifted = SimpleNamespace(monotonic=lambda: time.monotonic() + skip[0])
    monkeypatch.setattr(order_mod, "clock", shifted, raising=False)  # absent without the change
    monkeypatch.setattr(order_mod, "OPEN_ORDERS_TIMEOUT", 0.2)
    server = uvicorn.Server(
        uvicorn.Config(main.app, host="127.0.0.1", port=0, lifespan="off", log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "the backend didn't start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield ib, f"http://127.0.0.1:{port}", skip
    server.should_exit = True
    thread.join(10)


def test_an_unanswered_open_order_list_end_to_end(backend):
    ib, url, skip = backend
    with httpx.Client(base_url=url, timeout=30) as http:

        def health():
            return http.get("/health").json()

        def alert():
            return discord_notifier.health_alerts(health(), now_ny()).get("open_orders")

        assert http.get("/orders/open").status_code == 200
        assert health()["open_orders"] == {"unanswered_s": None} and alert() is None
        assert preflight.check_open_orders(url)[0][0] == preflight.OK

        ib.silent = True
        assert http.get("/orders/open").status_code == 504
        assert alert() is None  # one miss: not yet
        skip[0] += 200  # it goes on: the next miss is 200 s after the first
        close = http.post("/positions/close/XYZ")
        assert (
            close.status_code == 504 and "nothing was cancelled or sent" in close.json()["detail"]
        )
        assert ib.sent == [] and ib.held == 10
        assert health()["open_orders"]["unanswered_s"] >= 200
        assert "closing a position is refused" in alert()
        assert preflight.check_open_orders(url)[0][0] == preflight.FAIL

        # what the alert says still works
        assert http.post("/orders/cancel-all").status_code == 200 and ib.global_cancels == 1
        assert http.post("/positions/close-all").status_code == 200
        assert ib.held == 0 and len(ib.sent) == 1

        ib.silent = False
        assert http.get("/orders/open").status_code == 200
        assert health()["open_orders"] == {"unanswered_s": None} and alert() is None
        assert preflight.check_open_orders(url)[0][0] == preflight.OK
