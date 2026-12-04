#!/usr/bin/env python3
"""Restart running algos so they load the code (and pinned run_env) on disk, and check each one.

Usage: scripts/restart_algos.py [--backend URL] [--stale] [--only KEY,...] [--first KEY,...]
                                [--during-rth] [--yes]

An algo process keeps the code it imported when it started: a deploy reaches it only after a
restart (``/algos/`` reports what it is missing as ``code_stale`` / ``run_env_stale``). This
script restarts the running algos one at a time through the backend's own routes, the way the
dashboard's Stop / Start do it: ``POST /algos/{key}/stop`` (SIGINT: positions keep their broker
stops), wait until it is down, ``POST /algos/{key}/start`` with the sessions it was running, then
checks that

- it is running again with nothing stale (``code_stale == []``, ``run_env_stale == {}``),
- it still owns the symbols it owned before (its ledger survives a restart), and
- every owned symbol whose broker stop was ``ok`` before is ``ok`` again (an algo re-adopts its
  stops on start; an algo without broker stops by design is not checked).

Without ``--yes`` it only prints the plan. ``--stale`` restarts only the algos with stale code or
run_env; ``--only`` names them; ``--first`` puts some ahead of the rest (e.g. the algos that trade
overnight). It refuses unless ``/health`` reports a paper account (``paper_trading``, a DU
account) connected to IB, and during the regular session unless ``--during-rth``: a restart is a
risk event, best done while the market is closed. One algo failing a check stops the run; exit
status 1 on any failure.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

WAIT_DOWN_S = 30.0  # SIGINT -> process gone
WAIT_UP_S = 90.0  # start -> running, nothing stale, stops re-adopted
POLL_S = 2.0


class Backend:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "X-Order-Ref": "manual:restart"},
        )
        try:
            with urllib.request.urlopen(r, timeout=60) as f:
                return f.status, json.loads(f.read())
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            except ValueError:
                return e.code, None
        except urllib.error.URLError, TimeoutError, ValueError:
            return 0, None


def guard(health: dict | None, during_rth: bool) -> list[str]:
    """Why the run may not go ahead (empty: it may)."""
    if not health:
        return ["no /health answer"]
    why = []
    if health.get("mode") != "paper_trading":
        why.append(f"mode is {health.get('mode')!r}, not paper_trading")
    if not any(str(a).startswith("DU") for a in health.get("accounts") or []):
        why.append("no paper (DU) account")
    if not health.get("ib_connected"):
        why.append("IB not connected")
    if health.get("session") == "RTH" and not during_rth:
        why.append("regular session (pass --during-rth to restart anyway)")
    return why


def is_stale(a: dict) -> bool:
    return bool(a.get("code_stale")) or bool(a.get("run_env_stale"))


def plan(algos: list[dict], stale_only: bool, only: list[str], first: list[str]) -> list[str]:
    """The running algos to restart, in order: ``first`` (as given), then the rest as listed."""
    keys = [
        a["key"]
        for a in algos
        if a.get("running") and (not stale_only or is_stale(a)) and (not only or a["key"] in only)
    ]
    return [k for k in first if k in keys] + [k for k in keys if k not in first]


def protected(a: dict) -> set[str]:
    """Owned symbols whose expected broker stop covers them."""
    return {
        s
        for s, p in (a.get("protection") or {}).items()
        if p and p.get("expected") and p.get("status") == "ok"
    }


def problems_after(before: dict, after: dict | None) -> list[str]:
    """What is still wrong with a restarted algo (empty: done)."""
    if not after or not after.get("running"):
        return ["not running"]
    out = []
    if after.get("code_stale"):
        out.append(f"code still stale: {', '.join(after['code_stale'])}")
    if after.get("run_env_stale"):
        out.append(f"run_env still stale: {', '.join(after['run_env_stale'])}")
    lost = set(before.get("owned") or {}) - set(after.get("owned") or {})
    if lost:
        out.append(f"no longer owns {', '.join(sorted(lost))}")
    unprotected = protected(before) - protected(after)
    if unprotected:
        out.append(f"stop not ok again on {', '.join(sorted(unprotected))}")
    return out


def algos_by_key(be) -> dict:
    code, doc = be.call("GET", "/algos/")
    if code != 200 or not doc:
        return {}
    return {a["key"]: a for a in doc.get("data") or []}


def restart(be, key: str, before: dict, sleep=time.sleep, log=print) -> list[str]:
    """Stop, wait, start with the same sessions, wait until checked. Returns the problems left."""
    code, doc = be.call("POST", f"/algos/{key}/stop")
    if code != 200:
        return [f"stop refused ({code}): {(doc or {}).get('detail')}"]
    waited = 0.0
    while algos_by_key(be).get(key, {}).get("running"):
        if waited >= WAIT_DOWN_S:
            return [f"still running {WAIT_DOWN_S:.0f} s after stop"]
        sleep(POLL_S)
        waited += POLL_S
    body = {"sessions": before["active_sessions"]} if before.get("configurable_sessions") else {}
    code, doc = be.call("POST", f"/algos/{key}/start", body)
    if code != 200:
        return [f"start refused ({code}): {(doc or {}).get('detail')}"]
    waited, left = 0.0, ["not checked"]
    while waited <= WAIT_UP_S:
        left = problems_after(before, algos_by_key(be).get(key))
        if not left:
            return []
        sleep(POLL_S)
        waited += POLL_S
    return left


def main(argv=None, be=None, sleep=time.sleep) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--backend", default="http://localhost:8000")
    ap.add_argument("--stale", action="store_true", help="only algos with stale code / run_env")
    ap.add_argument("--only", default="", help="comma-separated algo keys")
    ap.add_argument("--first", default="", help="comma-separated keys to restart first")
    ap.add_argument("--during-rth", action="store_true")
    ap.add_argument("--yes", action="store_true", help="act (default: print the plan)")
    args = ap.parse_args(argv)
    be = be or Backend(args.backend)
    split = lambda s: [x for x in s.split(",") if x]  # noqa: E731

    code, health = be.call("GET", "/health")
    why = guard(health if code == 200 else None, args.during_rth)
    if why:
        print("REFUSED: " + "; ".join(why))
        return 1
    algos = algos_by_key(be)
    keys = plan(list(algos.values()), args.stale, split(args.only), split(args.first))
    if not keys:
        print("nothing to restart")
        return 0
    for k in keys:
        a = algos[k]
        print(
            f"  {k:24} owned {sorted(a.get('owned') or {})} stops ok {sorted(protected(a))}"
            f" stale {len(a.get('code_stale') or [])} files / env {sorted(a.get('run_env_stale') or {})}"
        )
    if not args.yes:
        print(f"plan only: {len(keys)} algo(s); --yes to restart them")
        return 0
    for k in keys:
        left = restart(be, k, algos[k], sleep=sleep)
        print(
            f"{'ok  ' if not left else 'FAIL'} {k}" + ("" if not left else ": " + "; ".join(left))
        )
        if left:
            print("stopped: fix this algo before restarting the others")
            return 1
    print(f"restarted {len(keys)} algo(s), each running current code with its stops re-adopted")
    return 0


if __name__ == "__main__":
    sys.exit(main())
