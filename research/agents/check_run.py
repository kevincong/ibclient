#!/usr/bin/env python3
"""Keeps a run of the research team to its rules (README.md beside this file).

Usage:  check_run.py check RUN      every rule; exit 1 and the problems if one is broken
        check_run.py lock RUN ID    fixes judge/ID.py by its fingerprint
        check_run.py judge RUN ID   runs it on the unseen days, once

A run.json with "algo" improves a running algo: rounds, each with a stretch only the skeptic sees, and one finalist.
"""

import ast
import hashlib
import json
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "judges"))
from multiplicity import t_bar

IDEAS, VERSIONS, FINALISTS, RESEARCHERS = 2, 4, 3, 3
ROUNDS, IMPROVERS = 3, 2  # a run that improves an algo has one finalist
STATUS = ("open", "dropped", "finalist")
FIELDS = {"id", "researcher", "rule", "versions", "registered", "status"}
FULL_DATA = re.compile(r"backtest/data|scans_bars")
CHECK_DATA = re.compile(r"check[/\\'\"]")  # RUN/check/round<k>: the skeptic's


def today() -> str:
    return str(datetime.now(ZoneInfo("America/New_York")).date())


def read(path: Path) -> dict:
    got = json.loads(path.read_text())
    if not isinstance(got, dict):
        raise ValueError(f"{path.name}: not an object")
    return got


def fingerprint(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def paths(run: Path, idea: str) -> tuple[Path, Path, Path]:
    """The judge's script, its lock, its verdict."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", idea):
        sys.exit(f"not an id: {idea!r}")
    return tuple(run / "judge" / f"{idea}{end}" for end in (".py", ".lock.json", ".verdict.txt"))


def survives(idea: dict) -> bool:
    return str(idea.get("skeptic", "")).lower().startswith("survives")


def improves(plan: dict) -> bool:
    return "algo" in plan


def round_problems(plan: dict) -> list[str]:
    """Practice, then a check stretch per round that no earlier round has used, then the judge's days."""
    out, rounds, before = [], plan["rounds"], ""
    if not 1 <= len(rounds) <= ROUNDS:
        out.append(f"{len(rounds)} rounds, at most {ROUNDS}")
    for k, r in enumerate(rounds, 1):
        if not r["last_seen_day"] < r["check_first"] <= r["check_last"]:
            out.append(f"round {k}: its check must come after its last seen day")
        if r["check_first"] <= before:
            out.append(f"round {k}: its check reuses days of an earlier one")
        before = max(before, r["check_last"])
    if not before < plan["judge_first"] <= plan["judge_last"]:
        out.append("the judge's days must come after every check")
    if not (isinstance(plan["final_tests"], int) and plan["final_tests"] >= 1):
        out.append("final_tests: how many final tests all teams will run, at least 1")
    return out


def round_of(idea: dict, plan: dict) -> int:
    return idea.get("round", 0) if improves(plan) else 1


def problems(run: Path) -> list[str]:
    out = []
    try:
        plan = read(run / "run.json")
        ideas = [read(p) | {"file": p.stem} for p in sorted((run / "ideas").glob("*.json"))]
        if improves(plan):
            out += round_problems(plan)
        elif not plan["last_seen_day"] < plan["judge_first"] <= plan["judge_last"]:
            out.append("the judge's days must come after the last seen day")
        team = plan["researchers"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return [f"unreadable run: {type(e).__name__}: {e}"]
    most, last = (IMPROVERS, 1) if improves(plan) else (RESEARCHERS, FINALISTS)
    rounds = range(1, len(plan["rounds"]) + 1) if improves(plan) else range(1, 2)
    if len(team) > most:
        out.append(f"{len(team)} researchers, at most {most}")
    for idea in ideas:
        name = idea["file"]
        if missing := FIELDS - idea.keys():
            out.append(f"{name}: no {', '.join(sorted(missing))}")
            continue
        if idea["id"] != name:
            out.append(f"{name}: its id says {idea['id']}")
        if idea["researcher"] not in team:
            out.append(f"{name}: unknown researcher {idea['researcher']}")
        if not 1 <= len(idea["versions"]) <= VERSIONS:
            out.append(f"{name}: {len(idea['versions'])} versions, at most {VERSIONS}")
        if idea["status"] not in STATUS:
            out.append(f"{name}: status {idea['status']}")
        if round_of(idea, plan) not in rounds:
            out.append(f"{name}: no round {idea.get('round')}")
        chosen = idea.get("chosen") in range(len(idea["versions"]))
        if improves(plan) and idea.get("skeptic") and not chosen:  # one look at the check stretch
            out.append(f"{name}: checked without one chosen version")
        if idea["status"] == "finalist" and not survives(idea):
            out.append(f"{name}: a finalist the skeptic didn't pass")
    for who in team:
        for k in rounds:
            n = sum(i.get("researcher") == who and round_of(i, plan) == k for i in ideas)
            if n > IDEAS:
                out.append(f"{who}: {n} ideas, at most {IDEAS}")
    finalists = {i["file"] for i in ideas if i.get("status") == "finalist"}
    if len(finalists) > last:
        out.append(f"{len(finalists)} finalists, at most {last}")
    for path in sorted((run / "work").rglob("*.py")):
        if FULL_DATA.search(text := path.read_text()):
            out.append(f"{path.relative_to(run)}: reads the full data, not the copy")
        mine = path.relative_to(run / "work").parts[0] == "skeptic"
        if improves(plan) and not mine and CHECK_DATA.search(text):
            out.append(f"{path.relative_to(run)}: reads the skeptic's check stretch")
    for lock in sorted((run / "judge").glob("*.lock.json")):
        name = lock.name.removesuffix(".lock.json")
        script = paths(run, name)[0]
        if name not in finalists:
            out.append(f"{name}: locked, but not a finalist")
        if not script.is_file() or fingerprint(script) != read(lock)["sha256"]:
            out.append(f"{name}: the judge's script was changed after its lock")
    for verdict in sorted((run / "judge").glob("*.verdict.txt")):
        if not paths(run, verdict.name.removesuffix(".verdict.txt"))[1].is_file():
            out.append(f"{verdict.name}: a verdict without a lock")
    return out


def stop_on_problems(run: Path) -> None:
    if found := problems(run):
        sys.exit("\n".join(["refused:", *found]))


def lock(run: Path, idea: str) -> None:
    script, lockfile, _ = paths(run, idea)
    stop_on_problems(run)
    if lockfile.exists():
        sys.exit(f"{idea} is locked already")
    if not (run / "ideas" / f"{idea}.json").is_file() or not script.is_file():
        sys.exit(f"needs ideas/{idea}.json and judge/{idea}.py")
    if read(run / "ideas" / f"{idea}.json")["status"] != "finalist":
        sys.exit(f"{idea} is not a finalist")
    ast.parse(script.read_text())
    lockfile.write_text(json.dumps({"sha256": fingerprint(script), "locked": today()}))
    print(f"{idea} locked")


def bar(plan: dict) -> float:
    """The t a better version must reach: one final test of ``final_tests``, on this many weekdays."""
    first, last = date.fromisoformat(plan["judge_first"]), date.fromisoformat(plan["judge_last"])
    days = sum((first + timedelta(k)).weekday() < 5 for k in range((last - first).days + 1))
    return t_bar(plan["final_tests"], max(days - 1, 1))


def judge(run: Path, idea: str) -> str:
    script, lockfile, verdict = paths(run, idea)
    stop_on_problems(run)
    if not lockfile.is_file():
        sys.exit(f"{idea} is not locked")
    if verdict.exists():
        sys.exit(f"{idea} has had its one run: {verdict}")
    plan = read(run / "run.json")
    if today() <= plan["judge_last"]:
        sys.exit(f"the last judge day, {plan['judge_last']}, isn't over")
    call = [sys.executable, str(script), plan["judge_first"], plan["judge_last"]]
    if improves(plan):
        call += ["--bar", f"{bar(plan):.3f}"]
    ready = subprocess.run([*call, "--ready"], capture_output=True, text=True)
    if ready.returncode:  # nothing has been read yet: the one run isn't spent
        sys.exit(f"not ready: {(ready.stdout + ready.stderr).strip()[-600:]}")
    with open(verdict, "x") as f:  # made first: a run that dies has been spent too
        f.write("started\n")
        f.flush()
        done = subprocess.run(call, capture_output=True, text=True)
        f.write(done.stdout + done.stderr)
    lines = re.findall(r"^VERDICT (PASS|FAIL)$", done.stdout, re.M)
    money = re.findall(r"^MAKES MONEY (YES|NO)$", done.stdout, re.M)
    if done.returncode or len(lines) != 1 or (improves(plan) and len(money) != 1):
        sys.exit(f"{idea}: no clear verdict, and the run is spent: see {verdict}")
    print(f"{idea}: {lines[0]}" + (f", makes money: {money[0]}" if improves(plan) else ""))
    return lines[0]


def main(argv: list[str]) -> None:
    if len(argv) == 2 and argv[0] == "check":
        stop_on_problems(Path(argv[1]))
        print("all rules kept")
    elif len(argv) == 3 and argv[0] in ("lock", "judge"):
        (lock if argv[0] == "lock" else judge)(Path(argv[1]), argv[2])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
