#!/usr/bin/env python3
"""Validate research/REGISTRY.md: the table is well formed and consistent with the scripts.

Usage: python research/check_registry.py            (exit 1 and the problems if anything is off)

Also checks a local, git-ignored registry (PRIVATE below) against its own judges when it exists: each of its rows
has a stub here with the same ID (question `-`, script `none`), so the numbering stays append-only, and the stub
carries the local row's verdict (a judged row left OPEN here reads as a judge still to come).

Checks: nine columns; IDs R<number>, unique and in order; ISO dates; Verdict in PASS / FAIL / OPEN /
MEASURED / EXPLORED; Pre-reg in yes / no / n/a; Script is `judges/<file>` (the file must exist),
`CLI: ...`, `local: <path>` or `none`; an OPEN or PASS / FAIL row that is pre-registered needs a script
or `none` stated; and every judge in `judges/` is listed by at least one row (the helpers excepted),
so no judge script goes unrecorded. The variants-per-dataset table (between its markers) has a whole
`Count` per dataset, and a PASS row's Evidence shows a t at or above the multiplicity bar for the
variants it names on a dataset of that table (judges/multiplicity.py); a stub's PASS is checked on its
local row instead, which holds the evidence.

Day spans: a span written anywhere in a registry as `[days: SOURCE START..END = N]` is counted, not trusted.
SOURCE is `trading` (NYSE trading days), `scans:CODE` (days the Scan Recorder saved that scan) or `dir:NAME`
(date-named folders in backend/backtest/data/NAME). Past days count only if recorded; today and later count
as expected trading days. N must equal the count (a span counted by hand was wrong three times in two days).
"""

import os
import re
import sys
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "judges"))
import multiplicity  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(HERE), "backend"))
from app.core.market_calendar import is_trading_day  # noqa: E402

REGISTRY = os.path.join(HERE, "REGISTRY.md")
DATA = os.path.join(os.path.dirname(HERE), "backend", "backtest", "data")
SPAN = re.compile(r"\[days: (\S+) (\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2}) = (\d+)\]")
PRIVATE = os.path.join(HERE, "private", "REGISTRY.md")
VERDICTS = {"PASS", "FAIL", "OPEN", "MEASURED", "EXPLORED"}
PREREG = {"yes", "no", "n/a"}
HELPERS = {"explore_signals.py", "tick_synth.py", "multiplicity.py", "__init__.py"}  # imported by judges, not judges
COLUMNS = ["ID", "Date", "Question", "Data", "Variants", "Pre-reg", "Verdict", "Evidence", "Script"]


def rows(text: str) -> list[list[str]]:
    body = text.split("<!-- registry:start -->", 1)[1].split("<!-- registry:end -->", 1)[0]
    table = [line for line in body.splitlines() if line.startswith("|")]
    return [
        [c.strip() for c in line.strip().strip("|").split("|")] for line in table[2:]
    ]  # header + rule


def _recorded(source: str, day: str, data_dir: str) -> bool:
    if source.startswith("scans:"):
        base = os.path.join(data_dir, "scans", day, source.split(":", 1)[1])
        return os.path.exists(base + ".csv") or os.path.exists(base + ".parquet")
    return os.path.isdir(os.path.join(data_dir, source.split(":", 1)[1], day))


def span_count(source: str, start: str, end: str, data_dir: str = DATA, today: date | None = None):
    """(count, recorded, expected, missing): trading days of the span that count, of which recorded (past) and
    expected (today or later, not yet recorded); missing = past trading days with no recording (not counted)."""
    today = today or datetime.now(ZoneInfo("America/New_York")).date()
    recorded, expected, missing = [], [], []
    d, last = date.fromisoformat(start), date.fromisoformat(end)
    while d <= last:
        if is_trading_day(d):
            iso = d.isoformat()
            if source == "trading" or _recorded(source, iso, data_dir):
                recorded.append(iso)
            elif d >= today:
                expected.append(iso)
            else:
                missing.append(iso)
        d += timedelta(days=1)
    return len(recorded) + len(expected), recorded, expected, missing


def span_problems(text: str, data_dir: str = DATA, today: date | None = None) -> list[str]:
    problems = []
    for m in SPAN.finditer(text):
        source, start, end, n = m.group(1), m.group(2), m.group(3), int(m.group(4))
        if source != "trading" and not source.startswith(("scans:", "dir:")):
            problems.append(f"{m.group(0)}: source must be trading, scans:CODE or dir:NAME")
            continue
        if source != "trading" and not os.path.isdir(data_dir):
            continue  # a clone without the data can't count recordings
        count, rec, exp, miss = span_count(source, start, end, data_dir, today)
        if count != n:
            detail = f"{len(rec)} recorded + {len(exp)} expected"
            if miss:
                detail += f"; not recorded: {', '.join(miss)}"
            problems.append(f"{m.group(0)}: says {n}, the data gives {count} ({detail})")
    return problems


def check(path: str = REGISTRY, judges_dir: str | None = None, data_dir: str = DATA) -> list[str]:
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
    problems += multiplicity.table_problems(path)
    problems += span_problems(text, data_dir)
    counts = multiplicity.counts(REGISTRY, PRIVATE if path == REGISTRY else path)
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
            for name in (s.strip() for s in script.split(",")):  # a test may have several
                used.add(os.path.basename(name))
                if not os.path.exists(os.path.join(judges_dir, os.path.basename(name))):
                    problems.append(f"{rid}: script {name} does not exist")
        elif not (script.startswith(("CLI: ", "local: ")) or script == "none"):
            problems.append(
                f"{rid}: script must be judges/<file>, 'CLI: ...', 'local: <path>' or 'none'"
            )
        if verdict == "PASS" and _q != "-":  # a stub's evidence is on its local row (check_private)
            problems += multiplicity.pass_problems(rid, evidence, counts)
        if verdict in {"PASS", "FAIL"} and pre == "n/a":
            problems.append(f"{rid}: a PASS / FAIL needs pre-reg yes or no, not n/a")
    if os.path.isdir(judges_dir):
        for f in sorted(os.listdir(judges_dir)):
            if f.endswith(".py") and f not in HELPERS and f not in used:
                problems.append(f"judges/{f} is not listed in any row")
    return problems


def check_private(public: str = REGISTRY, private: str = PRIVATE) -> list[str]:
    """The local registry on its own, and each of its rows matched by a public stub of the same ID
    (question `-`); a stub with no local row is fine on a clone without it. No local file: []."""
    if not os.path.exists(private):
        return []
    problems = [f"private: {p}" for p in check(private)]
    with open(public) as f:
        pub = {r[0]: r for r in rows(f.read()) if len(r) == len(COLUMNS)}
    with open(private) as f:
        priv = {r[0]: r for r in rows(f.read()) if len(r) == len(COLUMNS)}
    for rid in priv:
        if rid not in pub:
            problems.append(f"{rid}: local row needs a public stub (question '-', script 'none')")
        elif pub[rid][2] != "-":
            problems.append(f"{rid}: in both registries in full: keep one (publish = replace the stub)")
        elif pub[rid][6] != priv[rid][6]:
            problems.append(f"{rid}: public stub says {pub[rid][6]}, the local row {priv[rid][6]}: copy the verdict to the stub")
    return problems


def main() -> int:
    problems = check() + check_private()
    for name, path in (("", REGISTRY), ("local: ", PRIVATE)):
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
