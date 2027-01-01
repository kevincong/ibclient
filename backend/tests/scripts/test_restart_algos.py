"""scripts/restart_algos.py: guard, plan, and the stop / start / check sequence against a fake
backend. No IBKR, no backend."""

import copy
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "restart_algos.py"
spec = importlib.util.spec_from_file_location("restart_algos", SCRIPT)
ra = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ra)

PAPER = {"mode": "paper_trading", "accounts": ["DU1"], "ib_connected": True, "session": "EXT"}
OK_STOP = {"status": "ok", "expected": True}


def algo(
    key,
    running=True,
    stale=("backend/app/core/orders/routing.py",),
    owned=None,
    protection=None,
    sessions=None,
):
    return {
        "key": key,
        "running": running,
        "code_stale": list(stale) if running else None,
        "run_env_stale": {} if running else None,
        "owned": owned or {},
        "protection": protection or {},
        "configurable_sessions": ["RTH", "EXT", "OVERNIGHT"] if sessions else [],
        "active_sessions": sessions or ["RTH"],
    }


class FakeBackend:
    """Stop takes one poll to land; start brings the algo back with nothing stale, its ledger and
    (unless ``lose_stop``) its stops as before."""

    def __init__(self, algos, health=PAPER, lose_stop=()):
        self.algos = {a["key"]: a for a in algos}
        self.health = health
        self.lose_stop = set(lose_stop)
        self.calls = []
        self.stopping = set()

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/health":
            return 200, self.health
        if path == "/algos/":
            for k in list(self.stopping):  # the SIGINT lands by the next read
                self.algos[k]["running"] = False
                self.stopping.discard(k)
            return 200, {"success": True, "data": copy.deepcopy(list(self.algos.values()))}
        key, verb = path.split("/")[2], path.split("/")[3]
        a = self.algos[key]
        if verb == "stop":
            self.stopping.add(key)
            return 200, {"success": True}
        a.update(running=True, code_stale=[], run_env_stale={})
        if key in self.lose_stop:
            a["protection"] = {s: {"status": "none", "expected": True} for s in a["protection"]}
        return 200, {"success": True}


def posts(be):
    return [(p, b) for m, p, b in be.calls if m == "POST"]


def test_guard_refuses_live_accounts_disconnected_and_rth():
    assert ra.guard(PAPER, False) == []
    assert ra.guard({**PAPER, "mode": "live_trading"}, False)
    assert ra.guard({**PAPER, "accounts": ["U123"]}, False)
    assert ra.guard({**PAPER, "ib_connected": False}, False)
    assert ra.guard({**PAPER, "session": "RTH"}, False)
    assert ra.guard({**PAPER, "session": "RTH"}, True) == []
    assert ra.guard(None, False) == ["no /health answer"]


def test_plan_orders_first_and_filters():
    algos = [algo("a"), algo("b", stale=()), algo("c"), algo("d", running=False)]
    assert ra.plan(algos, False, [], []) == ["a", "b", "c"]  # running only
    assert ra.plan(algos, True, [], []) == ["a", "c"]  # stale only
    assert ra.plan(algos, False, [], ["c", "zz"]) == ["c", "a", "b"]
    assert ra.plan(algos, False, ["b"], []) == ["b"]
    env = algo("e", stale=())
    env["run_env_stale"] = {"TTR_EXCLUDE": {"running": "x", "current": "y"}}
    assert ra.plan([env], True, [], []) == ["e"]


def test_without_yes_nothing_is_sent(capsys):
    be = FakeBackend([algo("a")])
    assert ra.main([], be=be, sleep=lambda s: None) == 0
    assert posts(be) == [] and "plan only" in capsys.readouterr().out


def test_restarts_in_order_with_their_sessions_and_checks_each():
    news = algo("news_sentiment", owned={"UNH": 2.0}, sessions=["RTH", "EXT", "OVERNIGHT"])
    orb = algo("orb", owned={"BA": 5.0}, protection={"BA": OK_STOP})
    be = FakeBackend([orb, news])
    assert ra.main(["--yes", "--first", "news_sentiment"], be=be, sleep=lambda s: None) == 0
    assert posts(be) == [
        ("/algos/news_sentiment/stop", None),
        ("/algos/news_sentiment/start", {"sessions": ["RTH", "EXT", "OVERNIGHT"]}),
        ("/algos/orb/stop", None),
        ("/algos/orb/start", {}),
    ]


def test_a_lost_stop_fails_and_stops_the_run(capsys):
    orb = algo("orb", owned={"BA": 5.0}, protection={"BA": OK_STOP})
    be = FakeBackend([orb, algo("vwap")], lose_stop={"orb"})
    assert ra.main(["--yes"], be=be, sleep=lambda s: None) == 1
    out = capsys.readouterr().out
    assert "FAIL orb: stop not ok again on BA" in out
    assert ("/algos/vwap/stop", None) not in posts(be)  # the others wait


def test_refused_on_a_live_account():
    be = FakeBackend([algo("a")], health={**PAPER, "mode": "live_trading", "accounts": ["U1"]})
    assert ra.main(["--yes"], be=be, sleep=lambda s: None) == 1
    assert posts(be) == []
