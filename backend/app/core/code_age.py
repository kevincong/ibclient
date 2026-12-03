"""Which source files a running algo has not picked up yet.

An algo process imports its code once. After a deploy it keeps running the old version of every
file it imported until it is restarted (2026-12-03: #300 changed the overnight routing in
``algo/utils`` and ``app/core``, and the running algos kept the old one). This finds the project
files a script imports, directly or through other project files, by reading their ``import``
statements (no code is run), and reports those modified after the process started.
"""

import ast
import os
import subprocess
import time
from functools import lru_cache


def _resolve(module: str, roots: tuple[str, ...]) -> str | None:
    """A module name -> its project file (a module or a package's __init__), or None."""
    parts = module.split(".")
    for root in roots:
        base = os.path.join(root, *parts)
        for path in (base + ".py", os.path.join(base, "__init__.py")):
            if os.path.isfile(path):
                return path
    return None


@lru_cache(maxsize=512)
def _imports(path: str, mtime: float, roots: tuple[str, ...]) -> tuple[str, ...]:
    """The project files ``path`` imports (cached per file version)."""
    try:
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), path)
    except OSError, SyntaxError, ValueError:
        return ()
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative: from the file's own package
                pkg = os.path.dirname(path)
                for _ in range(node.level - 1):
                    pkg = os.path.dirname(pkg)
                base = (
                    [os.path.join(pkg, *(node.module or "").split("."))] if node.module else [pkg]
                )
                for b in base:
                    for name in [""] + [a.name for a in node.names]:
                        p = os.path.join(b, name) if name else b
                        for cand in (p + ".py", os.path.join(p, "__init__.py")):
                            if os.path.isfile(cand):
                                names.append("\0" + cand)
                continue
            if node.module:
                names.append(node.module)
                # ``from pkg import mod`` may name a submodule
                names += [f"{node.module}.{a.name}" for a in node.names]
    found = []
    for name in names:
        if name.startswith("\0"):
            found.append(name[1:])
            continue
        parts = name.split(".")
        # a package's __init__ runs for every dotted import below it
        for i in range(1, len(parts) + 1):
            hit = _resolve(".".join(parts[:i]), roots)
            if hit:
                found.append(hit)
    return tuple(sorted(set(found)))


def import_closure(script: str, roots: list[str]) -> set[str]:
    """``script`` and every project file it imports, transitively."""
    key = tuple(os.path.normpath(r) for r in [os.path.dirname(script), *roots])
    seen: set[str] = set()
    todo = [os.path.normpath(script)]
    while todo:
        path = todo.pop()
        if path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        todo += [os.path.normpath(p) for p in _imports(path, os.path.getmtime(path), key)]
    return seen


def _seconds(etime: str) -> int:
    """``ps`` elapsed time ``[[dd-]hh:]mm:ss`` -> seconds."""
    days, _, rest = etime.strip().rpartition("-")
    fields = [int(x) for x in rest.split(":")]
    while len(fields) < 3:
        fields.insert(0, 0)
    h, m, s = fields
    return (int(days) if days else 0) * 86400 + h * 3600 + m * 60 + s


def started_at(pids: list[int]) -> dict[int, float]:
    """pid -> the process's start time (epoch seconds, to the second), for the pids alive."""
    if not pids:
        return {}
    try:
        out = subprocess.run(
            ["ps", "-o", "pid=,etime=", "-p", ",".join(str(p) for p in pids)],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except OSError, subprocess.SubprocessError:
        return {}
    now = time.time()
    result = {}
    for line in out.splitlines():
        pid, _, etime = line.strip().partition(" ")
        try:
            result[int(pid)] = now - _seconds(etime)
        except ValueError:
            continue
    return result


def changed_since(files: set[str], start: float, base: str) -> list[str]:
    """The files modified after ``start`` (paths relative to ``base``), sorted.
    One second of slack: ``ps`` reports the start to the second."""
    out = []
    for path in files:
        try:
            if os.path.getmtime(path) > start + 1:
                out.append(os.path.relpath(path, base))
        except OSError:
            continue
    return sorted(out)
