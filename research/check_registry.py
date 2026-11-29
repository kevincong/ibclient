#!/usr/bin/env python3
"""Validate research/REGISTRY.md: the table is well formed and consistent with the scripts.

Usage: python research/check_registry.py            (exit 1 and the problems if anything is off)

Also checks research/private/REGISTRY.md (git-ignored, open hypotheses) against research/private/judges when that
folder exists: the public registry keeps a `private` stub for each of its rows (same ID), so the numbering stays
append-only in public without showing the idea.

Checks: nine columns; IDs R<number>, unique and in order; ISO dates; Verdict in PASS / FAIL / OPEN /
MEASURED / EXPLORED; Pre-reg in yes / no / n/a; Script is `judges/<file>` (the file must exist),
`CLI: ...`, `local: <path>`, `none` or `private` (a stub of a row in the private registry); an OPEN or PASS / FAIL row that is pre-registered needs a script
or `none` stated; and every judge in `judges/` is listed by at least one row (the helpers excepted),
so no judge script goes unrecorded.
"""

import os
import re
import sys
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
REGISTRY = os.path.join(HERE, "REGISTRY.md")
PRIVATE = os.path.join(HERE, "private", "REGISTRY.md")
VERDICTS = {"PASS", "FAIL", "OPEN", "MEASURED", "EXPLORED"}
PREREG = {"yes", "no", "n/a"}
HELPERS = {"explore_signals.py", "tick_synth.py", "__init__.py"}  # imported by judges, not judges
COLUMNS = ["ID", "Date", "Question", "Data", "Variants", "Pre-reg", "Verdict", "Evidence", "Script"]


def rows(text: str) -> list[list[str]]:
    body = text.split("<!-- registry:start -->", 1)[1].split("<!-- registry:end -->", 1)[0]
    table = [line for line in body.splitlines() if line.startswith("|")]
    return [
        [c.strip() for c in line.strip().strip("|").split("|")] for line in table[2:]
    ]  # header + rule


def check(path: str = REGISTRY, judges_dir: str | None = None) -> list[str]:
    problems = []
    with open(path) as f:
        text = f.read()
    if "<!-- registry:start -->" not in text or "<!-- registry:end -->" not in text:
        return ["registry markers missing"]
    body = text.split("<!-- registry:start -->", 1)[1].split("<!-- registry:end -->", 1)[0]
    header = [c.strip() for c in body.strip().splitlines()[0].strip("|").split("|")]
    if header != COLUMNS:
        problems.append(f"header is {header}, expected {COLUMNS}")
    judges_dir = judges_dir or os.path.join(os.path.dirname(path), "judges")
    seen, last, used = set(), 0, set()
    for r in rows(text):
        if len(r) != len(COLUMNS):
            problems.append(
                f"row with {len(r)} columns (need {len(COLUMNS)}): {' | '.join(r)[:70]}"
            )
            continue
        rid, day, _q, _data, var, pre, verdict, evidence, script = r
        m = re.fullmatch(r"R(\d+)", rid)
        if not m:
            problems.append(f"{rid}: ID must look like R12")
        else:
            n = int(m.group(1))
            if rid in seen:
                problems.append(f"{rid}: duplicate ID")
            if n <= last:
                problems.append(f"{rid}: IDs must increase (after R{last})")
            last = max(last, n)
        seen.add(rid)
        try:
            date.fromisoformat(day)
        except ValueError:
            problems.append(f"{rid}: date {day!r} is not YYYY-MM-DD")
        if verdict not in VERDICTS:
            problems.append(f"{rid}: verdict {verdict!r} not in {sorted(VERDICTS)}")
        if pre not in PREREG:
            problems.append(f"{rid}: pre-reg {pre!r} not in {sorted(PREREG)}")
        if not var or not evidence:
            problems.append(f"{rid}: variants and evidence must not be empty")
        if script.startswith("judges/"):
            used.add(os.path.basename(script))
            if not os.path.exists(os.path.join(judges_dir, os.path.basename(script))):
                problems.append(f"{rid}: script {script} does not exist")
        elif not (script.startswith(("CLI: ", "local: ")) or script in ("none", "private")):
            problems.append(
                f"{rid}: script must be judges/<file>, 'CLI: ...', 'local: <path>', 'none' or 'private'"
            )
        if verdict in {"PASS", "FAIL"} and pre == "n/a":
            problems.append(f"{rid}: a PASS / FAIL needs pre-reg yes or no, not n/a")
    if os.path.isdir(judges_dir):
        for f in sorted(os.listdir(judges_dir)):
            if f.endswith(".py") and f not in HELPERS and f not in used:
                problems.append(f"judges/{f} is not listed in any row")
    return problems


def check_private(public: str = REGISTRY, private: str = PRIVATE) -> list[str]:
    """The private registry on its own, and each public `private` stub matched by a private row
    of the same ID (and none of the private rows shown in full in public). No private file: []."""
    if not os.path.exists(private):
        return []
    problems = [f"private: {p}" for p in check(private)]
    with open(public) as f:
        pub = {r[0]: r for r in rows(f.read()) if len(r) == len(COLUMNS)}
    with open(private) as f:
        priv = {r[0]: r for r in rows(f.read()) if len(r) == len(COLUMNS)}
    for rid, r in pub.items():
        if r[8] == "private" and rid not in priv:
            problems.append(f"{rid}: public stub has no row in the private registry")
    for rid in priv:
        if rid not in pub:
            problems.append(f"{rid}: private row needs a public stub (script 'private')")
        elif pub[rid][8] != "private":
            problems.append(f"{rid}: in both registries in full: keep one (publish = replace the stub)")
    return problems


def main() -> int:
    problems = check() + check_private()
    for name, path in (("", REGISTRY), ("private: ", PRIVATE)):
        if not os.path.exists(path):
            continue
        with open(path) as f:
            table = rows(f.read())
        counts = {v: sum(1 for r in table if len(r) == 9 and r[6] == v) for v in sorted(VERDICTS)}
        print(f"{name}{len(table)} experiments: " + ", ".join(f"{n} {v}" for v, n in counts.items()))
    for p in problems:
        print("PROBLEM:", p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
