#!/usr/bin/env python3
"""Keeps a run of the research team to its rules (README.md beside this file).

Usage:  check_run.py check RUN      every rule; exit 1 and the problems if one is broken
        check_run.py lock RUN ID    fixes judge/ID.py by its fingerprint
        check_run.py judge RUN ID   runs it on the unseen days, once
"""

import ast
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IDEAS, VERSIONS, FINALISTS, RESEARCHERS = 2, 4, 3, 3
STATUS = ("open", "dropped", "finalist")
FIELDS = {"id", "researcher", "rule", "versions", "registered", "status"}
FULL_DATA = re.compile(r"backtest/data|scans_bars")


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


def problems(run: Path) -> list[str]:
    out = []
    try:
        plan = read(run / "run.json")
        ideas = [read(p) | {"file": p.stem} for p in sorted((run / "ideas").glob("*.json"))]
        if not plan["last_seen_day"] < plan["judge_first"] <= plan["judge_last"]:
            out.append("the judge's days must come after the last seen day")
        team = plan["researchers"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return [f"unreadable run: {type(e).__name__}: {e}"]
    if len(team) > RESEARCHERS:
        out.append(f"{len(team)} researchers, at most {RESEARCHERS}")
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
        if idea["status"] == "finalist" and not survives(idea):
            out.append(f"{name}: a finalist the skeptic didn't pass")
    for who in team:
        n = sum(i.get("researcher") == who for i in ideas)
        if n > IDEAS:
            out.append(f"{who}: {n} ideas, at most {IDEAS}")
    finalists = {i["file"] for i in ideas if i.get("status") == "finalist"}
    if len(finalists) > FINALISTS:
        out.append(f"{len(finalists)} finalists, at most {FINALISTS}")
    for path in sorted((run / "work").rglob("*.py")):
        if FULL_DATA.search(path.read_text()):
            out.append(f"{path.relative_to(run)}: reads the full data, not the copy")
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
    ready = subprocess.run([*call, "--ready"], capture_output=True, text=True)
    if ready.returncode:  # nothing has been read yet: the one run isn't spent
        sys.exit(f"not ready: {(ready.stdout + ready.stderr).strip()[-600:]}")
    with open(verdict, "x") as f:  # made first: a run that dies has been spent too
        f.write("started\n")
        f.flush()
        done = subprocess.run(call, capture_output=True, text=True)
        f.write(done.stdout + done.stderr)
    lines = re.findall(r"^VERDICT (PASS|FAIL)$", done.stdout, re.M)
    if done.returncode or len(lines) != 1:
        sys.exit(f"{idea}: no clear verdict, and the run is spent: see {verdict}")
    print(f"{idea}: {lines[0]}")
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
