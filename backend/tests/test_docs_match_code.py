"""The written reference against the code: every route is in docs/api.md under its method and nothing else is, and every
setting the code reads from the environment is described somewhere. A route or setting added, renamed or removed
without its documentation fails here."""

import ast
import re
from pathlib import Path

import main

ROOT = Path(__file__).resolve().parents[2]
METHODS = {"GET", "POST", "PUT", "DELETE"}
# Set by the operating system, or by a tool for the processes it starts: nothing a user would set.
NOT_SETTINGS = {"HOME", "PATH"}


def same(path: str) -> str:
    """Without the names of its parameters and without its query."""
    return re.sub(r"\{[^}]*\}", "{}", path.split("?")[0])


def test_every_route_is_documented_and_every_documented_route_exists():
    real = {
        (method.upper(), same(path))
        for path, methods in main.app.openapi()["paths"].items()
        for method in methods
    } - {("GET", "/")}
    written = set()
    for line in (ROOT / "docs/api.md").read_text().splitlines():
        cells = line.split("|")
        if len(cells) > 3 and cells[1].strip() in METHODS:
            paths = re.findall(r"`(/[^`\s]*)`", cells[2])
            written |= {(cells[1].strip(), same(path)) for path in paths}
    assert len(written) > 50
    assert sorted(real - written) == [], "not in docs/api.md"
    assert sorted(written - real) == [], "in docs/api.md, but not in the code"


def settings(source: str) -> set[str]:
    """Names read by os.environ.get / os.environ[...] / os.environ.setdefault / os.getenv."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and node.args:
            called, name = ast.unparse(node.func), node.args[0]
            if not re.search(r"(^|\.)(environ\.(get|setdefault|pop)|getenv)$", called):
                continue
        elif isinstance(node, ast.Subscript) and ast.unparse(node.value).endswith("environ"):
            name = node.slice
        else:
            continue
        if isinstance(name, ast.Constant) and isinstance(name.value, str):
            found.add(name.value)
    return found


def test_settings_are_found_however_they_are_read():
    source = (
        'import os\nfrom os import environ, getenv\nos.environ.get("A", "1")\nos.environ["B"]\n'
        'environ.setdefault("C", "x")\ngetenv("D")\nother.get("NO")\nos.environ.get(name)\n'
    )
    assert settings(source) == {"A", "B", "C", "D"}


def sources() -> list[str]:
    files = [
        *(ROOT / "backend/app").rglob("*.py"),
        *(ROOT / "backend/agents").glob("*.py"),
        *(ROOT / "backend/algo").glob("*.py"),  # not algo/private: those are the user's own
        *(ROOT / "backend/algo/utils").glob("*.py"),
        *(ROOT / "backend").glob("*.py"),
    ]
    return [p.read_text() for p in files]


def test_every_setting_is_documented():
    read = set().union(*(settings(s) for s in sources())) - NOT_SETTINGS
    assert len(read) > 100
    pages = [ROOT / "README.md", ROOT / ".env.example", *(ROOT / "docs").glob("*.md")]
    text = "\n".join(p.read_text() for p in [*pages, *(ROOT / "backend").glob("*/README.md")])
    assert sorted(v for v in read if not re.search(rf"\b{v}\b", text)) == []


def test_the_settings_table_gives_the_codes_defaults():
    """Only the rows that begin with a plain value, and the settings whose default is one."""
    code = {}
    for node in (n for s in sources() for n in ast.walk(ast.parse(s))):
        if (
            isinstance(node, ast.Call)
            and re.search(r"environ\.get$|getenv$", ast.unparse(node.func))
            and len(node.args) == 2
            and all(isinstance(a, ast.Constant) for a in node.args)
        ):
            code[node.args[0].value] = str(node.args[1].value)
    table = (ROOT / "backend/algo/README.md").read_text()
    page = dict(re.findall(r"^\| `([A-Z0-9_]+)` *\| `([^`]*)`", table, re.M))
    both = page.keys() & code.keys()
    assert len(both) > 50
    assert {k: page[k] for k in both} == {k: code[k] for k in both}
